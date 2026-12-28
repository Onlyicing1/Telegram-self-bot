"""
AI latency instrumentation — one bounded, correlated trace per AI request.

This module is the SINGLE place that measures where an AI answer's time goes.
It does not execute, schedule, retry or decide anything: callers open a trace,
wrap a stage, and read bounded numbers back.

Design rules:

  * Monotonic timing only (``time.perf_counter``). Wall-clock is never used for
    a duration.
  * One trace per AI request, keyed by the correlation id the handler already
    generates (``backend.ai.diagnostics.new_request_id``). The active trace is
    a ``ContextVar``, so awaited work (provider, tools, delivery, DB dispatch)
    records onto the request that owns the task without threading an argument
    through every signature.
  * Every stage records a duration, an outcome (``ok`` / ``failed`` /
    ``timeout`` / ``cancelled`` / ``skipped``) and a small, allow-listed set of
    metadata keys. A skipped stage is recorded explicitly, so \"not run\" is
    never confused with \"ran fast\".
  * Spans may NEST (``ai_engine`` contains ``provider_request``, ``tool_execution``
    …). A stage records the number of spans that enclosed it (``depth``, printed
    only when > 0), so a reader can see that stage durations OVERLAP and must
    not be summed. A parent is recorded when it closes, so it appears in the
    list after its children.
  * Storage is bounded: at most ``MAX_STAGES`` per request and
    ``MAX_FINISHED_TRACES`` finished snapshots in RAM. Completed traces are
    emitted as ONE structured log line (``AI_LATENCY_TRACE``) that reports can
    aggregate into P50/P95 per stage.
  * Privacy: metadata values are allow-listed keys with machine-shaped values
    only (numbers, booleans, short tokens without whitespace). Message text,
    prompts, provider payloads, credentials, owner ids and chat ids are never
    accepted.
  * Nothing here raises. Instrumentation can never change a request's result.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping

logger = logging.getLogger(__name__)

#: Hard cap on recorded stages per request (a runaway tool loop cannot grow the
#: trace without bound). Extra stages are dropped and counted.
MAX_STAGES = 64
#: Hard cap on finished trace snapshots kept for ``summary()`` (RAM only).
MAX_FINISHED_TRACES = 64
#: Hard cap on accepted metadata keys per trace.
MAX_META_KEYS = 32
#: A metadata string longer than this (or containing whitespace) is dropped: it
#: could carry content instead of a machine token.
MAX_META_VALUE_CHARS = 48
#: Machine-shaped keys that legitimately need a longer single token (e.g. a
#: bounded list of assigned provider/model pairs). Still no whitespace.
LONG_TOKEN_KEYS = frozenset({
    "model_assignment", "reassignment_reasons", "provider_limits",
    "retry_reasons",
})
LONG_TOKEN_CHARS = 256

#: Outcomes an instrumentation caller may report.
OUTCOME_OK = "ok"
OUTCOME_FAILED = "failed"
OUTCOME_TIMEOUT = "timeout"
OUTCOME_CANCELLED = "cancelled"
OUTCOME_SKIPPED = "skipped"

#: Only these keys may enter a trace. They describe stages, counts, capability
#: names and outcomes — never content, ids or credentials.
ALLOWED_META_KEYS = frozenset({
    "call",
    "provider",
    "model",
    "tool",
    "round",
    "attempt",
    "calls",
    "retries",
    "messages",
    "truncated",
    "chunks",
    "count",
    "success",
    "reason",
    "failure_type",
    "finish_state",
    "status",
    "source",
    "label",
    "stage",
    "provider_calls",
    "provider_retries",
    "tool_calls",
    "db_calls",
    "db_ms",
    "db_failures",
    "skipped_stages",
    "dropped_stages",
    "activation_reason",
    "estimated_input_tokens",
    "chunk_count",
    "concurrency",
    "chunk_budget",
    "failures",
    "synthesis_ms",
    "total_latency_ms",
    "delivery_outcome",
    "delivery_confirmed",
    "provider_success",
    "model_assignment",
    "model_count",
    "chunk_index",
    "hierarchical",
    "levels",
    "chunks_completed",
    "chunks_failed",
    "chunks_retried",
    "chunks_total",
    "chunks_pending",
    "chunks_in_flight",
    "chunks_split",
    "total_attempts",
    "reassignment_reasons",
    "retry_reasons",
    "provider_limits",
    "synthesis_status",
    "synthesis_error",
    "partial_summary",
    "estimated_output_tokens",
    "cooldown_s",
    "remaining_s",
    "reduction_depth",
    "group_count",
    "group_size",
    "target_budget",
    "split_depth",
})

_current: contextvars.ContextVar["LatencyTrace | None"] = contextvars.ContextVar(
    "ai_latency_trace", default=None
)
#: Number of spans currently open in this context (nesting depth).
_depth: contextvars.ContextVar[int] = contextvars.ContextVar(
    "ai_latency_depth", default=0
)
#: Monotonic instant the Telegram update reached the AI handler, set before the
#: trace exists so receipt→dispatch is measurable.
_update_at: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "ai_latency_update_at", default=None
)
_finished: deque[dict[str, Any]] = deque(maxlen=MAX_FINISHED_TRACES)


def _safe_meta(meta: Mapping[str, Any] | None) -> dict[str, Any]:
    """Keep only allow-listed, machine-shaped metadata values.

    ``None`` is dropped: an absent fact must not render as ``key=None``.
    """
    clean: dict[str, Any] = {}
    if not meta:
        return clean
    for key, value in meta.items():
        if key not in ALLOWED_META_KEYS:
            continue
        if value is None:
            continue
        if isinstance(value, bool) or isinstance(value, (int, float)):
            clean[key] = value
        elif isinstance(value, str):
            token = value.strip()
            max_chars = (
                LONG_TOKEN_CHARS if key in LONG_TOKEN_KEYS
                else MAX_META_VALUE_CHARS
            )
            if token and len(token) <= max_chars and not any(
                char.isspace() or not char.isprintable() for char in token
            ):
                clean[key] = token
    return clean


def _current_depth() -> int:
    try:
        return max(0, int(_depth.get(0)))
    except Exception:  # noqa: BLE001
        return 0


@dataclass(frozen=True)
class LatencyStage:
    """One measured stage of a request."""

    name: str
    duration_ms: float
    outcome: str
    meta: dict[str, Any] = field(default_factory=dict)


class LatencyTrace:
    """The bounded latency record of ONE AI request."""

    __slots__ = (
        "correlation_id",
        "started_at",
        "stages",
        "meta",
        "finished",
        "dropped_stages",
        "skipped_stages",
        "_stage_count",
    )

    def __init__(self, correlation_id: str, *,
                 started_at: float | None = None) -> None:
        self.correlation_id = correlation_id
        self.started_at = time.perf_counter() if started_at is None else started_at
        self.stages: list[LatencyStage] = []
        self.meta: dict[str, Any] = {}
        self.finished = False
        self.dropped_stages = 0
        self.skipped_stages = 0
        self._stage_count = 0

    # ── Recording ──

    def record_stage(
        self,
        name: str,
        duration_ms: float,
        outcome: str = OUTCOME_OK,
        *,
        _depth: int | None = None,
        **meta: Any,
    ) -> None:
        if self.finished:
            return
        if self._stage_count >= MAX_STAGES:
            self.dropped_stages += 1
            return
        try:
            clean = _safe_meta(meta)
            if len(clean) > MAX_META_KEYS:
                clean = dict(list(clean.items())[:MAX_META_KEYS])
            # Nesting depth is owned by this module, never by a caller, so it
            # cannot be spoofed through the metadata allow-list.
            if _depth and _depth > 0:
                clean["depth"] = int(_depth)
            stage_outcome = outcome if isinstance(outcome, str) and outcome else OUTCOME_OK
            if stage_outcome == OUTCOME_SKIPPED:
                self.skipped_stages += 1
            self.stages.append(
                LatencyStage(
                    name=name[:48],
                    duration_ms=max(0.0, round(float(duration_ms), 3)),
                    outcome=stage_outcome[:16],
                    meta=clean,
                )
            )
            self._stage_count += 1
        except Exception:  # noqa: BLE001 — instrumentation never raises
            pass

    def mark_skipped(self, name: str, reason: str = "") -> None:
        """Record a stage that deliberately did not run."""
        meta = {"reason": reason} if reason else {}
        self.record_stage(
            name, 0.0, OUTCOME_SKIPPED, _depth=_current_depth(), **meta
        )

    def set_meta(self, **meta: Any) -> None:
        """Attach allow-listed facts to the request as a whole."""
        if self.finished:
            return
        try:
            self.meta.update(_safe_meta(meta))
            if len(self.meta) > MAX_META_KEYS:
                self.meta = dict(list(self.meta.items())[:MAX_META_KEYS])
        except Exception:  # noqa: BLE001
            pass

    def note_db(self, duration_ms: float, *, failed: bool = False) -> None:
        """Accumulate one database round trip (count + total time)."""
        if self.finished:
            return
        try:
            self.meta["db_calls"] = int(self.meta.get("db_calls", 0)) + 1
            self.meta["db_ms"] = round(
                float(self.meta.get("db_ms", 0.0)) + max(0.0, float(duration_ms)), 3
            )
            if failed:
                self.meta["db_failures"] = int(self.meta.get("db_failures", 0)) + 1
        except Exception:  # noqa: BLE001
            pass

    # ── Reporting ──

    def snapshot(self, outcome: str = "unknown") -> dict[str, Any]:
        total_ms = max(0.0, (time.perf_counter() - self.started_at) * 1000.0)
        return {
            "id": self.correlation_id,
            "outcome": outcome,
            "total_ms": round(total_ms, 3),
            "stages": [
                {
                    "name": stage.name,
                    "duration_ms": stage.duration_ms,
                    "outcome": stage.outcome,
                    "meta": dict(stage.meta),
                }
                for stage in self.stages
            ],
            "meta": dict(self.meta),
            "dropped_stages": self.dropped_stages,
            "skipped_stages": self.skipped_stages,
        }


class _Span:
    """A time-boxed region of the active trace (sync and async usable)."""

    __slots__ = ("_trace", "_name", "_meta", "_started", "_depth", "_open")

    def __init__(self, trace: LatencyTrace | None, name: str,
                 meta: Mapping[str, Any] | None) -> None:
        self._trace = trace
        self._name = name
        self._meta: dict[str, Any] = dict(meta or {})
        self._started = 0.0
        self._depth = 0
        self._open = False

    def add_meta(self, **meta: Any) -> None:
        """Add a fact this stage only learns while it is running."""
        self._meta.update(meta)

    def _begin(self) -> "_Span":
        if self._trace is not None:
            try:
                self._started = time.perf_counter()
                # A span's own depth is the number of spans already open.
                self._depth = _current_depth()
                _depth.set(self._depth + 1)
                self._open = True
            except Exception:  # noqa: BLE001
                self._trace = None
        return self

    def _end(self, exc: BaseException | None) -> None:
        if self._trace is None:
            return
        try:
            duration_ms = (time.perf_counter() - self._started) * 1000.0
            outcome = OUTCOME_OK
            if exc is not None:
                if isinstance(exc, asyncio.TimeoutError):
                    outcome = OUTCOME_TIMEOUT
                elif isinstance(exc, asyncio.CancelledError):
                    outcome = OUTCOME_CANCELLED
                else:
                    outcome = OUTCOME_FAILED
            self._trace.record_stage(
                self._name, duration_ms, outcome, _depth=self._depth, **self._meta
            )
        except Exception:  # noqa: BLE001
            pass
        finally:
            if self._open:
                self._open = False
                try:
                    _depth.set(self._depth)
                except Exception:  # noqa: BLE001
                    pass

    def __enter__(self) -> "_Span":
        return self._begin()

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._end(exc)
        return False

    async def __aenter__(self) -> "_Span":
        return self._begin()

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        self._end(exc)
        return False


# ── Public API ──


def begin_update() -> None:
    """Mark the instant the Telegram update reached the handler."""
    try:
        _update_at.set(time.perf_counter())
    except Exception:  # noqa: BLE001
        pass


def take_update_at() -> float | None:
    """Read AND consume this update's receipt instant.

    Consuming it is what keeps the marker from leaking into a later request
    that happens to run in the same context.
    """
    try:
        value = _update_at.get()
        _update_at.set(None)
        return value
    except Exception:  # noqa: BLE001
        return None


def pending_update_at() -> float | None:
    """The receipt instant of this update, if the handler marked one (peek)."""
    try:
        return _update_at.get()
    except Exception:  # noqa: BLE001
        return None


def begin(correlation_id: str, *,
          started_at: float | None = None) -> LatencyTrace:
    """Start the trace of one AI request and make it the active trace."""
    trace = LatencyTrace(correlation_id, started_at=started_at)
    try:
        _current.set(trace)
        _depth.set(0)
    except Exception:  # noqa: BLE001
        pass
    return trace


def current() -> LatencyTrace | None:
    """The active request trace, or ``None`` outside an AI request."""
    try:
        return _current.get()
    except Exception:  # noqa: BLE001
        return None


def stage(name: str, **meta: Any) -> _Span:
    """Measure a named stage of the active trace (a no-op outside a trace)."""
    return _Span(current(), name, meta)


def record_stage(name: str, duration_ms: float, outcome: str = OUTCOME_OK,
                 **meta: Any) -> None:
    """Record a duration the caller already measured."""
    trace = current()
    if trace is None:
        return
    trace.record_stage(name, duration_ms, outcome, _depth=_current_depth(), **meta)


def mark_skipped(name: str, reason: str = "") -> None:
    """Record that a stage deliberately did not run for this request."""
    trace = current()
    if trace is not None:
        trace.mark_skipped(name, reason)


def set_meta(**meta: Any) -> None:
    """Attach request-level facts (providers, retries, counts)."""
    trace = current()
    if trace is not None:
        trace.set_meta(**meta)


def note_db(duration_ms: float, *, failed: bool = False) -> None:
    """Attribute one database round trip to the active AI request."""
    trace = current()
    if trace is not None:
        trace.note_db(duration_ms, failed=failed)


def _format_stages(trace: LatencyTrace) -> str:
    parts = []
    for stage_obj in trace.stages:
        extra = ""
        if stage_obj.meta:
            extra = "(" + ",".join(
                f"{key}={value}" for key, value in sorted(stage_obj.meta.items())
            ) + ")"
        parts.append(
            f"{stage_obj.name}:{stage_obj.duration_ms:.1f}:{stage_obj.outcome}{extra}"
        )
    return ",".join(parts) or "-"


def finish(trace: LatencyTrace | None, *, outcome: str = "unknown") -> dict[str, Any] | None:
    """Close a trace, emit ONE structured line, and keep a bounded snapshot."""
    if trace is None or trace.finished:
        return None
    snapshot: dict[str, Any] | None = None
    try:
        snapshot = trace.snapshot(outcome=outcome)
        trace.finished = True
        _finished.append(snapshot)
        meta_text = " ".join(
            f"{key}={value}" for key, value in sorted(snapshot["meta"].items())
        )
        logger.info(
            "AI_LATENCY_TRACE id=%s outcome=%s total_ms=%.1f "
            "stage_count=%d dropped=%d skipped=%d %s stages=%s",
            trace.correlation_id,
            outcome,
            snapshot["total_ms"],
            len(trace.stages),
            trace.dropped_stages,
            trace.skipped_stages,
            meta_text or "-",
            _format_stages(trace),
        )
    except Exception:  # noqa: BLE001 — logging can never break a request
        pass
    finally:
        try:
            if _current.get() is trace:
                _current.set(None)
                _depth.set(0)
        except Exception:  # noqa: BLE001
            pass
    return snapshot


# ── Aggregation (in-process P50/P95 for reports and tests) ──

def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = int(round((len(ordered) - 1) * fraction))
    return round(ordered[min(max(index, 0), len(ordered) - 1)], 3)


def recent(limit: int = 20) -> list[dict[str, Any]]:
    """The most recent finished snapshots (newest last)."""
    if limit <= 0:
        return []
    return list(_finished)[-limit:]


def summary(limit: int | None = None) -> dict[str, Any]:
    """P50/P95 total and per-stage latency over the recent traces.

    Scope and limits — read them before quoting a number:

      * The sample is the NEWEST ``limit`` traces of THIS process' in-memory
        ring (``MAX_FINISHED_TRACES`` = 64). A restart, a second worker process
        or a trace older than the ring is not in the sample.
      * ``limit`` selects the newest N; ``None`` uses every retained trace.
      * Percentiles are nearest-rank on values already rounded to 3 decimals.
        ``p95`` of fewer than 20 samples is effectively the maximum.
      * Requests and stages are NOT filtered by outcome: a failed, skipped or
        timed-out request counts wherever it recorded. Use the ``outcomes``
        counts and the per-stage ``count`` to see how representative a stage's
        sample is.
      * A stage's sample is only the requests that RECORDED that stage, so
        stage counts differ from ``requests``. ``skipped`` stages are included
        with their zero duration: quote a stage's P50/P95 only for the
        ``ok`` subset, which this function does not split.
      * Stage durations nest (``depth`` > 0). Never sum stage percentiles; use
        ``total_ms`` for end-to-end latency.
    """
    traces = list(_finished)
    if limit is not None and limit > 0:
        traces = traces[-limit:]
    totals = [float(item.get("total_ms", 0.0)) for item in traces]
    per_stage: dict[str, list[float]] = {}
    outcomes: dict[str, int] = {}
    for item in traces:
        outcomes[str(item.get("outcome", "unknown"))] = (
            outcomes.get(str(item.get("outcome", "unknown")), 0) + 1
        )
        for stage_obj in item.get("stages", []):
            per_stage.setdefault(str(stage_obj.get("name", "")), []).append(
                float(stage_obj.get("duration_ms", 0.0))
            )
    return {
        "requests": len(traces),
        "outcomes": outcomes,
        "total_ms": {
            "p50": _percentile(totals, 0.50),
            "p95": _percentile(totals, 0.95),
        },
        "stages": {
            name: {
                "count": len(values),
                "p50": _percentile(values, 0.50),
                "p95": _percentile(values, 0.95),
            }
            for name, values in sorted(per_stage.items())
        },
    }


def iter_stages(snapshot: Mapping[str, Any]) -> Iterator[tuple[str, float, str]]:
    """Yield ``(name, duration_ms, outcome)`` for a snapshot (test helper)."""
    for stage_obj in snapshot.get("stages", []):
        yield (
            str(stage_obj.get("name", "")),
            float(stage_obj.get("duration_ms", 0.0)),
            str(stage_obj.get("outcome", "")),
        )


def reset_for_tests() -> None:
    """Clear the finished-trace ring and the active/receipt context."""
    _finished.clear()
    try:
        _current.set(None)
        _depth.set(0)
        _update_at.set(None)
    except Exception:  # noqa: BLE001
        pass
