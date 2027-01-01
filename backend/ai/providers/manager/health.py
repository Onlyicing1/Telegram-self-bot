"""
Provider health/cooldown state machine with a circuit breaker.

Per-provider availability state with a monotonic cooldown clock. The
``ProviderManager`` consults this before routing a request and updates it
after each failure/success, so a rate-limited or failing provider is
temporarily skipped instead of being retried forever.

States:
    healthy      → available
    cooling_down → skipped until the monotonic deadline passes
    quarantined  → skipped after a run of consecutive failures
    disabled     → skipped until configuration changes (auth failures)

A provider that fails ``QUARANTINE_AFTER_FAILURES`` times in a row is
quarantined for ``QUARANTINE_SECONDS``. Failures carry different penalties
(see ``FAILURE_PENALTIES``): a 429 honors the server's retry-after, a timeout
is short, a malformed/quality failure is longer. After quarantine expires the
provider automatically re-enters the pool; ``record_success`` clears the
failure streak so a recovered provider is fully trusted again.

This is NOT a second supervisor — it is pure per-provider routing state
owned by the ``ProviderManager``.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

logger = logging.getLogger(__name__)

#: Failures eligible for ONE immediate retry before cooldown.
RETRYABLE_FAILURES = frozenset({"network", "timeout", "server"})
#: Auth and billing failures are terminal for the provider until
#: configuration changes — retrying them only spends traffic on a wall.
AUTH_FAILURES = frozenset({"auth", "billing"})

DEFAULT_COOLDOWN_SECONDS = 60.0
MAX_COOLDOWN_SECONDS = 300.0

#: Consecutive failures that push a provider into quarantine (circuit open).
QUARANTINE_AFTER_FAILURES = 5
#: How long a quarantined provider stays out of the pool.
QUARANTINE_SECONDS = 600.0

#: Per-failure-category cooldown penalties. ``rate_limited`` is resolved from
#: the provider's retry-after by the caller; ``request``/``model_not_found``
#: are permanent config errors and are never cooled down (see the manager);
#: ``empty_response``/``structured_output`` are request-level quality signals
#: handled by the router's failover path (no cooldown on a single occurrence).
FAILURE_PENALTIES: dict[str, float] = {
    "timeout": 30.0,
    "server": 60.0,
    "network": 60.0,
    "malformed": 120.0,
    "quality": 120.0,
    "empty_response": 30.0,
    "structured_output": 120.0,
    "tool_call": 60.0,
    "unknown": 60.0,
}

#: Canonical normalized failure categories. Provider-specific error strings
#: (HTTP status, provider error codes, vendor messages) never travel past
#: this layer — the rest of LifeOS reasons about these categories only.
FAILURE_CATEGORIES: frozenset[str] = frozenset({
    "auth",              # 401/403 — disabled until configuration changes
    "billing",           # 402 — disabled; credits/budget must be restored
    "rate_limited",      # 429 / quota — cooldown, honor Retry-After
    "model_not_found",   # 404 dead/retired model — (provider, model) unavailable
    "timeout",           # request timeout — retry once, then fail over
    "network",           # connection/reset — retry once, then fail over
    "server",            # 5xx — bounded retry, then fail over
    "request",           # 4xx invalid request — deterministic repair or fail over
    "tool_call",         # provider emitted an unusable tool call
    "structured_output", # malformed structured output / all-malformed tool calls
    "empty_response",    # success with no text and no tool call
    "malformed",         # unparsable provider response body
    "unknown",           # anything unclassified
})


#: What a provider's own 429 body establishes about the limit's scope. The
#: router must not invent a scope the response does not prove.
_PROVIDER_QUOTA_MARKERS: tuple[str, ...] = (
    "insufficient_quota",
    "insufficient quota",
    "exceeded your current quota",
    "billing",
    "credit balance",
    "out of credits",
    "account_deactivated",
    "account deactivated",
    "payment required",
)

#: Markers of a limit the provider describes PER MODEL.
_MODEL_SCOPE_MARKERS: tuple[str, ...] = (
    "rate limit reached for model",
    "rate limit reached for",
    "model rate limit",
    "requests per minute for",
    "tokens per minute for",
)


#: What a provider's own error text says when a MODEL cannot accept a
#: tool/function-calling request. Provider capability flags are provider-wide;
#: these markers are the per-model evidence the router can act on.
_TOOL_REJECTION_MARKERS: tuple[str, ...] = (
    "does not support tool",
    "does not support function",
    "tool calling is not supported",
    "tool use is not supported",
    "tools are not supported",
    "function calling is not supported",
    "unsupported tool",
    "no endpoints found that support tool",
)

#: The provider's own numbers in a token-per-minute rejection.
_LIMIT_NUMBER_RE = re.compile(r"limit\s+([\d,]+)")
_REQUESTED_NUMBER_RE = re.compile(r"requested\s+([\d,]+)")


def _error_text(metadata: dict[str, Any] | None, text: str = "") -> str:
    """Bounded provider error text (never the raw response body)."""
    meta = metadata or {}
    parts = [
        str(meta.get(key) or "")
        for key in (
            "provider_error_message",
            "provider_error_code",
            "provider_error_type",
            "provider_error_reasons",
            "error",
            "text",
        )
    ]
    parts.append(str(text or ""))
    return " ".join(parts).lower()


def is_tool_capability_rejection(
    metadata: dict[str, Any] | None, text: str = "",
) -> bool:
    """True when the provider says THIS model cannot accept tool calling.

    Only a tool/function rejection qualifies: an ordinary invalid request must
    never be read as a missing capability. The caller still decides the scope
    — evidence about one model is never a provider-wide verdict.
    """
    blob = _error_text(metadata, text)
    if "tool" not in blob and "function" not in blob:
        return False
    return any(marker in blob for marker in _TOOL_REJECTION_MARKERS)


def _first_number(pattern: re.Pattern[str], blob: str) -> int:
    match = pattern.search(blob)
    if match is None:
        return 0
    try:
        return int(match.group(1).replace(",", ""))
    except ValueError:
        return 0


def request_exceeds_rate_limit(metadata: dict[str, Any] | None, text: str = "") -> bool:
    """True when ONE request is larger than the provider's own token budget.

    A token-per-minute limit is a per-minute budget, not a context window.
    Only the provider's own numbers count, and only the case that no wait can
    fix: the request's own token count is ABOVE the stated limit. A window
    that is merely used up (``requested <= limit``) is not a size problem and
    is left to the existing cooldown/failover rules.
    """
    blob = _error_text(metadata, text)
    if "token" not in blob:
        return False
    limit = _first_number(_LIMIT_NUMBER_RE, blob)
    requested = _first_number(_REQUESTED_NUMBER_RE, blob)
    if limit <= 0 or requested <= 0:
        return False
    return requested > limit


def classify_rate_limit_scope(metadata: dict[str, Any] | None, model: str = "") -> str:
    """Return the rate-limit scope the provider's own 429 evidence establishes.

    ``"model"`` only when the response names THIS model and describes a
    model-level limit; ``"provider"`` for account/quota/billing limits;
    otherwise ``"unknown"`` — which the router treats as provider-wide,
    because firing a possibly-exhausted shared quota at every sibling model
    is exactly what this distinction exists to prevent.
    """
    meta = metadata or {}
    explicit = str(meta.get("rate_limit_scope") or "").strip().lower()
    if explicit in ("model", "provider"):
        return explicit
    text = " ".join(
        str(meta.get(key) or "")
        for key in (
            "provider_error_message",
            "provider_error_code",
            "provider_error_type",
            "error",
            "text",
        )
    ).lower()
    if not text.strip():
        return "unknown"
    if any(marker in text for marker in _PROVIDER_QUOTA_MARKERS):
        return "provider"
    model_id = (model or "").strip().lower()
    if (
        model_id
        and model_id in text
        and any(marker in text for marker in _MODEL_SCOPE_MARKERS)
    ):
        return "model"
    return "unknown"


class ProviderHealthState:
    HEALTHY = "healthy"
    COOLING_DOWN = "cooling_down"
    DISABLED = "disabled"
    QUARANTINED = "quarantined"


class ProviderHealthTracker:
    """Tracks per-provider availability, concurrency, and failure streaks.

    The cooldown clock uses ``time.monotonic()`` so it is immune to wall-clock
    jumps. Concurrency is enforced with a per-provider ``asyncio.Semaphore``;
    providers with a low concurrency ceiling (e.g. Z.ai) can declare a tighter
    override.
    """

    __slots__ = (
        "_cooldown_until",
        "_disabled",
        "_default_concurrency",
        "_concurrency_overrides",
        "_semaphores",
        "_consecutive_failures",
        "_consecutive_successes",
        "_quarantine_until",
        "_last_failure_category",
        "_model_until",
        "_model_failures",
        "_model_quarantine_until",
        "_failure_threshold",
        "_quarantine_seconds",
    )

    def __init__(
        self,
        default_concurrency: int = 4,
        concurrency_overrides: dict[str, int] | None = None,
        failure_threshold: int | None = None,
        quarantine_seconds: float | None = None,
    ) -> None:
        self._cooldown_until: dict[str, float] = {}
        self._disabled: set[str] = set()
        self._default_concurrency = max(1, default_concurrency)
        self._concurrency_overrides = dict(concurrency_overrides or {})
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        self._consecutive_failures: dict[str, int] = {}
        self._consecutive_successes: dict[str, int] = {}
        self._quarantine_until: dict[str, float] = {}
        self._last_failure_category: dict[str, str] = {}
        self._model_until: dict[tuple[str, str], float] = {}
        self._model_failures: dict[tuple[str, str], int] = {}
        self._model_quarantine_until: dict[tuple[str, str], float] = {}
        self._failure_threshold = max(
            1,
            int(failure_threshold if failure_threshold is not None else QUARANTINE_AFTER_FAILURES),
        )
        self._quarantine_seconds = max(
            0.0,
            float(quarantine_seconds if quarantine_seconds is not None else QUARANTINE_SECONDS),
        )

    def configure_policy(
        self,
        *,
        failure_threshold: int | None = None,
        quarantine_seconds: float | None = None,
    ) -> None:
        """Apply the owner's runtime quarantine policy (no restart needed)."""
        if failure_threshold is not None:
            self._failure_threshold = max(1, int(failure_threshold))
        if quarantine_seconds is not None:
            self._quarantine_seconds = max(0.0, float(quarantine_seconds))

    def failure_threshold(self) -> int:
        return self._failure_threshold

    def quarantine_seconds(self) -> float:
        return self._quarantine_seconds

    # ── State ──

    def state(self, name: str) -> str:
        if name in self._disabled:
            return ProviderHealthState.DISABLED
        q_until = self._quarantine_until.get(name)
        if q_until is not None and time.monotonic() < q_until:
            return ProviderHealthState.QUARANTINED
        until = self._cooldown_until.get(name)
        if until is not None and time.monotonic() < until:
            return ProviderHealthState.COOLING_DOWN
        return ProviderHealthState.HEALTHY

    def is_available(self, name: str) -> bool:
        return self.state(name) == ProviderHealthState.HEALTHY

    def mark_cooling_down(self, name: str, seconds: float, category: str = "") -> None:
        seconds = min(max(0.0, float(seconds)), MAX_COOLDOWN_SECONDS)
        self._cooldown_until[name] = time.monotonic() + seconds
        logger.info(
            "PROVIDER_COOLDOWN provider=%s category=%s seconds=%.1f",
            name, category or "unknown", seconds,
        )

    def enforce_provider_wait(
        self, name: str, seconds: float, category: str = "rate_limited",
    ) -> None:
        """Extend a provider wait to at least ``seconds`` (no cooldown cap).

        Maintenance persists a provider-level 429 backoff so a restart or
        deployment cannot retry earlier than the stored next-eligible time.
        """
        try:
            wait = max(0.0, float(seconds))
        except (TypeError, ValueError):
            return
        if wait <= 0 or name in self._disabled:
            return
        now = time.monotonic()
        deadline = now + wait
        quarantine = self._quarantine_until.get(name)
        if quarantine is not None and quarantine > now:
            if deadline > quarantine:
                self._quarantine_until[name] = deadline
        else:
            current = self._cooldown_until.get(name, 0.0)
            if deadline > current:
                self._cooldown_until[name] = deadline
        self._last_failure_category.setdefault(name, category)
        logger.info(
            "PROVIDER_COOLDOWN provider=%s category=%s seconds=%.1f",
            name, category, wait,
        )

    def mark_disabled(self, name: str) -> None:
        self._disabled.add(name)
        self._cooldown_until.pop(name, None)
        self._quarantine_until.pop(name, None)
        self._consecutive_failures.pop(name, None)
        logger.warning("provider-health: '%s' disabled until configuration changes", name)

    def mark_healthy(self, name: str) -> None:
        """Fully reset a provider's health (cooldown, quarantine, streaks)."""
        self._cooldown_until.pop(name, None)
        self._disabled.discard(name)
        self._quarantine_until.pop(name, None)
        self._consecutive_failures.pop(name, None)
        self._consecutive_successes.pop(name, None)
        self._last_failure_category.pop(name, None)

    # ── Circuit breaker / failure recording ──

    def record_failure(
        self,
        name: str,
        category: str = "unknown",
        retry_after: float | None = None,
    ) -> str:
        """Record a failure and apply a category-specific penalty.

        Returns the new state. Repeated consecutive failures quarantine the
        provider (circuit opens); a single failure only cools it down with the
        penalty appropriate for the failure category. The triggering category
        is remembered (``last_failure_category``) so observability can say
        WHY a provider is cooling down without guessing.
        """
        self._consecutive_successes.pop(name, None)
        n = self._consecutive_failures.get(name, 0) + 1
        self._consecutive_failures[name] = n
        self._last_failure_category[name] = category

        if n >= self._failure_threshold:
            self._quarantine_until[name] = time.monotonic() + self._quarantine_seconds
            self._cooldown_until.pop(name, None)
            logger.warning(
                "PROVIDER_QUARANTINED provider=%s failures=%d seconds=%.0f",
                name, n, self._quarantine_seconds,
            )
            return ProviderHealthState.QUARANTINED

        if category == "rate_limited" and retry_after is not None:
            seconds = float(retry_after)
        else:
            seconds = FAILURE_PENALTIES.get(category, DEFAULT_COOLDOWN_SECONDS)
        self.mark_cooling_down(name, seconds, category)
        return ProviderHealthState.COOLING_DOWN

    def record_success(self, name: str) -> None:
        """Record a successful request — clears failure streaks and quarantine."""
        was_quarantined = self._is_quarantined_now(name)
        self._consecutive_failures.pop(name, None)
        self._consecutive_successes[name] = self._consecutive_successes.get(name, 0) + 1
        self._cooldown_until.pop(name, None)
        self._quarantine_until.pop(name, None)
        self._disabled.discard(name)
        self._last_failure_category.pop(name, None)
        if was_quarantined:
            logger.info("PROVIDER_RECOVERED provider=%s", name)

    def _is_quarantined_now(self, name: str) -> bool:
        until = self._quarantine_until.get(name)
        return until is not None and time.monotonic() < until

    def consecutive_failures(self, name: str) -> int:
        return self._consecutive_failures.get(name, 0)

    def consecutive_successes(self, name: str) -> int:
        return self._consecutive_successes.get(name, 0)

    def cooldown_remaining(self, name: str) -> float:
        until = self._cooldown_until.get(name)
        if until is None:
            return 0.0
        return max(0.0, until - time.monotonic())

    def quarantine_remaining(self, name: str) -> float:
        until = self._quarantine_until.get(name)
        if until is None:
            return 0.0
        return max(0.0, until - time.monotonic())

    def last_failure_category(self, name: str) -> str:
        """The normalized category that triggered the current recovery state.

        Empty string when unknown (e.g. the provider was never failed or
        already recovered) — callers must not guess a reason.
        """
        return self._last_failure_category.get(name, "")

    # ── Model-level state ──

    def model_state(self, name: str, model: str) -> str:
        if not model:
            return ProviderHealthState.HEALTHY
        key = (name, model)
        q_until = self._model_quarantine_until.get(key)
        if q_until is not None and time.monotonic() < q_until:
            return ProviderHealthState.QUARANTINED
        until = self._model_until.get(key)
        if until is not None and time.monotonic() < until:
            return ProviderHealthState.COOLING_DOWN
        return ProviderHealthState.HEALTHY

    def is_model_available(self, name: str, model: str) -> bool:
        return self.model_state(name, model) == ProviderHealthState.HEALTHY

    def model_cooldown_remaining(self, name: str, model: str) -> float:
        until = self._model_until.get((name, model))
        if until is None:
            return 0.0
        return max(0.0, until - time.monotonic())

    def model_failure_streak(self, name: str, model: str) -> int:
        return self._model_failures.get((name, model), 0)

    def model_quarantine_remaining(self, name: str, model: str) -> float:
        until = self._model_quarantine_until.get((name, model))
        if until is None:
            return 0.0
        return max(0.0, until - time.monotonic())

    def record_model_failure(
        self,
        name: str,
        model: str,
        category: str = "unknown",
        retry_after: float | None = None,
    ) -> str:
        """Cool down or quarantine ONE (provider, model) pair.

        The provider keeps its state. Consecutive failures on the pair open
        its model circuit for the configured quarantine duration; after that
        the pair is eligible again and a success resets the streak.
        """
        if not model:
            return ProviderHealthState.HEALTHY
        key = (name, model)
        n = self._model_failures.get(key, 0) + 1
        self._model_failures[key] = n
        if n >= self._failure_threshold:
            self._model_quarantine_until[key] = time.monotonic() + self._quarantine_seconds
            self._model_until.pop(key, None)
            logger.warning(
                "PROVIDER_MODEL_QUARANTINED provider=%s model=%s failures=%d seconds=%.0f",
                name, model, n, self._quarantine_seconds,
            )
            return ProviderHealthState.QUARANTINED
        if category == "rate_limited" and retry_after is not None:
            seconds = float(retry_after)
        else:
            seconds = FAILURE_PENALTIES.get(category, DEFAULT_COOLDOWN_SECONDS)
        self.mark_model_cooling(name, model, seconds, category)
        return ProviderHealthState.COOLING_DOWN

    def mark_model_cooling(
        self, name: str, model: str, seconds: float, category: str = "",
    ) -> None:
        if not model:
            return
        seconds = min(max(0.0, float(seconds)), MAX_COOLDOWN_SECONDS)
        self._model_until[(name, model)] = time.monotonic() + seconds
        logger.info(
            "PROVIDER_MODEL_COOLDOWN provider=%s model=%s category=%s seconds=%.1f",
            name, model, category or "unknown", seconds,
        )

    def record_model_success(self, name: str, model: str) -> None:
        if not model:
            return
        key = (name, model)
        was_quarantined = (
            self._model_quarantine_until.get(key) is not None
            and time.monotonic() < self._model_quarantine_until.get(key, 0.0)
        )
        self._model_until.pop(key, None)
        self._model_quarantine_until.pop(key, None)
        self._model_failures.pop(key, None)
        if was_quarantined:
            logger.info("PROVIDER_MODEL_RECOVERED provider=%s model=%s", name, model)

    # ── Concurrency ──

    def concurrency_limit(self, name: str) -> int:
        """Configured per-provider concurrency ceiling (read-only)."""
        return max(1, int(self._concurrency_overrides.get(name, self._default_concurrency)))

    def acquire(self, name: str) -> asyncio.Semaphore:
        if name not in self._semaphores:
            self._semaphores[name] = asyncio.Semaphore(self.concurrency_limit(name))
        return self._semaphores[name]

    # ── Introspection ──

    def model_snapshot(self) -> dict[tuple[str, str], dict[str, Any]]:
        """Active per-model cooldown/quarantine state (read-only).

        Used by Model Maintenance so its candidate selection honors the same
        ProviderManager state that runtime routing uses. Expired entries are
        omitted; the caller treats absence as healthy.
        """
        now = time.monotonic()
        result: dict[tuple[str, str], dict[str, Any]] = {}
        for key, until in self._model_until.items():
            if now < until:
                result[key] = {
                    "state": ProviderHealthState.COOLING_DOWN,
                    "cooldown_remaining_s": round(max(0.0, until - now), 2),
                    "quarantine_remaining_s": 0.0,
                }
        for key, until in self._model_quarantine_until.items():
            if now < until:
                result[key] = {
                    "state": ProviderHealthState.QUARANTINED,
                    "cooldown_remaining_s": 0.0,
                    "quarantine_remaining_s": round(max(0.0, until - now), 2),
                }
        return result

    def take_expired_provider_waits(self) -> set[str]:
        """Return and clear provider cooldown/quarantine entries that expired."""
        now = time.monotonic()
        expired: set[str] = set()
        for store in (self._cooldown_until, self._quarantine_until):
            for name in list(store):
                if store[name] <= now:
                    store.pop(name, None)
                    expired.add(name)
        return expired

    def take_expired_model_waits(self) -> set[tuple[str, str]]:
        """Return and clear per-model cooldown/quarantine entries that expired."""
        now = time.monotonic()
        expired: set[tuple[str, str]] = set()
        for store in (self._model_until, self._model_quarantine_until):
            for key in list(store):
                if store[key] <= now:
                    store.pop(key, None)
                    expired.add(key)
        return expired

    def snapshot(self) -> dict[str, dict[str, Any]]:
        now = time.monotonic()
        result: dict[str, dict[str, Any]] = {}
        for name, until in self._cooldown_until.items():
            if now < until:
                entry: dict[str, Any] = {
                    "state": ProviderHealthState.COOLING_DOWN,
                    "cooldown_remaining_s": round(max(0.0, until - now), 2),
                }
                if self._consecutive_failures.get(name):
                    entry["consecutive_failures"] = self._consecutive_failures[name]
                result[name] = entry
        for name, until in self._quarantine_until.items():
            if now < until:
                result[name] = {
                    "state": ProviderHealthState.QUARANTINED,
                    "cooldown_remaining_s": round(max(0.0, until - now), 2),
                    "consecutive_failures": self._consecutive_failures.get(name, 0),
                }
        for name in self._disabled:
            result[name] = {
                "state": ProviderHealthState.DISABLED,
                "cooldown_remaining_s": 0.0,
            }
        return result
