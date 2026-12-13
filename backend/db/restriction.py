"""Process-wide breaker for an explicit Supabase project restriction.

Supabase refuses EVERY request of a project that exceeded its egress quota and
answers with a body naming ``exceed_egress_quota``. That is not a transient
failure: no retry can succeed until the owner's plan changes, yet the
application used to issue one request per incoming Telegram message. Production
measured the consequence on 2026-12-02/03 — 58,423 ``task_event_query``
attempts, 58,298 of them failed, in 145 minutes — plus 449 ``scheduler_wake``
attempts and 403 unlabeled PostgREST requests that failed the same way.

The restriction is project-wide (every table and RPC), so it is recorded at the
two boundaries every Supabase caller already crosses:

* ``backend.db.transport.HTTP1Session.send`` — the one shared PostgREST
  transport, which also covers callers that dispatch through
  ``asyncio.to_thread`` directly;
* ``backend.db.client.run_sync_db`` — the one bounded dispatch, so a refused
  call never even occupies a worker thread.

Semantics, all bounded and process-local:

* **Explicit detection only.** A failure is a restriction when its exception
  chain carries the provider's own marker. Ordinary transport failures,
  timeouts, auth/authorization errors, empty results and permanent database
  errors are never classified here.
* **Fail fast inside the window.** While the window is open every caller raises
  ``SupabaseRestricted`` without opening a socket, so no component can keep
  hammering a project that is already known to be refused.
* **One cooperative recovery probe.** When the window expires exactly ONE
  caller is admitted as the probe; everyone else keeps failing fast. A probe
  that returns a non-restriction response recovers the project immediately.
* **Bounded escalation, no billing-cycle knowledge.** A probe that is still
  explicitly refused doubles the next window from 60 s up to a 900 s cap. The
  schedule is an engineering choice for request volume versus recovery
  latency, not a production-tuned value; any verified success resets it.
* **No stampede after a probe.** A probe that fails without a restriction
  response re-arms the CURRENT window instead of leaving the deadline in the
  past (which would turn every following call into another probe).
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator

RESTRICTION_REASON = "restricted"

#: The provider's own wording. A body is a restriction only when it names one
#: of these; nothing else is inferred from a status code or an exception class.
RESTRICTION_MARKERS = (
    "exceed_egress_quota",
    "exceed egress quota",
)

BASE_COOLDOWN_SECONDS = 60.0
MAX_COOLDOWN_SECONDS = 900.0

_MAX_CHAIN_LINKS = 8
_MAX_BODY_CHARS = 4096

_lock = threading.Lock()
_deadline = 0.0
_cooldown = 0.0
_probe_in_flight = False
_episode = 0


class SupabaseRestricted(RuntimeError):
    """Raised instead of a Supabase request while the project is restricted."""

    reason = RESTRICTION_REASON

    def __init__(self, retry_in: float = 0.0) -> None:
        self.retry_in = max(0.0, float(retry_in))
        super().__init__(
            "Supabase project is restricted by the provider (egress quota); "
            "the request was suppressed and the existing degraded path was used"
        )


def is_restriction(exc: BaseException | None) -> bool:
    """True only when the failure chain carries the provider's restriction."""
    if exc is None or isinstance(exc, SupabaseRestricted):
        return False
    seen: set[int] = set()
    current: Any = exc
    links = 0
    while current is not None and id(current) not in seen and links < _MAX_CHAIN_LINKS:
        seen.add(id(current))
        links += 1
        if any(_is_marker(text) for text in _texts_of(current)):
            return True
        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
    return False


def _is_marker(text: Any) -> bool:
    if not isinstance(text, str) or not text:
        return False
    lowered = text.casefold()
    return any(marker in lowered for marker in RESTRICTION_MARKERS)


def _texts_of(value: Any) -> Iterator[str]:
    """Bounded text surfaces of one chain link (never a URL or a token)."""
    if isinstance(value, str):
        yield value
        return
    for name in ("message", "details", "hint"):
        candidate = getattr(value, name, None)
        if isinstance(candidate, str):
            yield candidate
    try:
        yield str(value)
    except Exception:
        pass
    for arg in getattr(value, "args", ()) or ():
        if isinstance(arg, str):
            yield arg
        elif isinstance(arg, dict):
            for item in arg.values():
                if isinstance(item, str):
                    yield item
    response = getattr(value, "response", None)
    text = getattr(response, "text", None) if response is not None else None
    if isinstance(text, str):
        yield text


def is_restricted() -> bool:
    """True while the project is inside its restriction window."""
    deadline = _deadline
    return deadline > 0.0 and time.monotonic() < deadline


def seconds_remaining() -> float:
    """Seconds left in the current window (``0.0`` when healthy)."""
    deadline = _deadline
    if deadline <= 0.0:
        return 0.0
    return max(0.0, deadline - time.monotonic())


def raise_if_restricted() -> None:
    """Fail fast before a request is dispatched, while the window is open."""
    remaining = seconds_remaining()
    if remaining > 0.0:
        raise SupabaseRestricted(remaining)


def note_restriction() -> None:
    """Record a confirmed restriction and (re)arm the bounded window."""
    global _deadline, _cooldown, _episode
    now = time.monotonic()
    with _lock:
        if _deadline > 0.0 and now < _deadline:
            return  # already recorded for this window: never double-escalate
        _episode += 1
        _cooldown = min(max(_cooldown * 2.0, BASE_COOLDOWN_SECONDS), MAX_COOLDOWN_SECONDS)
        _deadline = now + _cooldown


def note_probe_failed() -> None:
    """A probe failed WITHOUT a restriction response: re-arm, do not escalate."""
    global _deadline
    now = time.monotonic()
    with _lock:
        if _deadline <= 0.0 or now < _deadline:
            return
        _deadline = now + max(_cooldown, BASE_COOLDOWN_SECONDS)


def note_success() -> None:
    """A verified request succeeded: the project is serving traffic again.

    A success received BEFORE the window expired belongs to a request that was
    admitted before the restriction was recorded (a straggler), so it is not
    evidence of recovery and never clears the window. Only the admitted probe —
    which runs after the deadline — can, and any success in the healthy state
    is a no-op.
    """
    global _deadline, _cooldown
    if _deadline <= 0.0:
        return
    now = time.monotonic()
    with _lock:
        if _deadline > 0.0 and now < _deadline:
            return
        _deadline = 0.0
        _cooldown = 0.0


def observe_exception(exc: BaseException | None) -> None:
    """Observe one failed request without changing how it is handled."""
    if is_restriction(exc):
        note_restriction()


def observe_response(response: Any) -> None:
    """Classify one received HTTP response for the shared transport."""
    try:
        status = int(getattr(response, "status_code", 0) or 0)
    except Exception:
        status = 0
    body = _response_text(response)
    if body is not None and _is_marker(body):
        note_restriction()
        return
    if body is None and status >= 500:
        return  # an unreadable server error is no evidence of recovery
    note_success()


def _response_text(response: Any) -> str | None:
    """The bounded response body, or ``None`` when it was never read."""
    try:
        content = response.content
    except Exception:
        return None
    if isinstance(content, (bytes, bytearray)):
        return bytes(content[:_MAX_BODY_CHARS]).decode("utf-8", "replace")
    return str(content)[:_MAX_BODY_CHARS]


@contextmanager
def request_scope() -> Iterator[bool]:
    """Admit one request, or fail fast; yield whether this call is the probe."""
    global _probe_in_flight
    probe = False
    with _lock:
        if _deadline > 0.0:
            now = time.monotonic()
            if now < _deadline or _probe_in_flight:
                raise SupabaseRestricted(max(0.0, _deadline - now))
            _probe_in_flight = True
            probe = True
    try:
        yield probe
    except BaseException:
        if probe:
            note_probe_failed()
        raise
    finally:
        if probe:
            with _lock:
                _probe_in_flight = False


def snapshot() -> dict[str, Any]:
    """Bounded observability snapshot (no payload, no identifiers)."""
    return {
        "episode": _episode,
        "restricted": is_restricted(),
        "seconds_remaining": seconds_remaining(),
        "cooldown_seconds": _cooldown,
        "probe_in_flight": _probe_in_flight,
    }


def reset_for_tests() -> None:
    """Clear every field (test isolation only; production never calls this)."""
    global _deadline, _cooldown, _probe_in_flight, _episode
    with _lock:
        _deadline = 0.0
        _cooldown = 0.0
        _probe_in_flight = False
        _episode = 0
