from __future__ import annotations

import asyncio
import copy
import errno
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from backend.ai.scheduling import EVENT_SCOPE_KEY, event_scope_chat_id
from backend.ai.task_contract import (
    PENDING_QUESTION_KEY,
    WAITING_ANSWER_STATUS,
    validate_ai_instruction,
    validate_pending_question,
    validate_prepared_action,
)
from backend.ai.task_trace import occurrence_trace

logger = logging.getLogger(__name__)
TASK_STATUSES = frozenset({"active", "paused", "completed", "failed", "expired", "deleted"})
OCCURRENCE_STATUSES = frozenset({"claimed", "running", "succeeded", "failed", "retry_pending", "cancelled", "expired", "interrupted", WAITING_ANSWER_STATUS})
TODO_SCHEDULE_TYPE = "todo"
SCHEDULE_TYPES = frozenset({"once", "interval", "daily", "weekly", "event", TODO_SCHEDULE_TYPE})
# The ONE unscheduled task kind: a basic Todo. A todo row has a title, a
# status (active/completed) and NO schedule, NO action and NO destination —
# the owner manages it from the Todo panel. It reuses this table, this
# repository and this version/CAS contract; the only difference is that it
# carries nothing the scheduler could ever run (``next_run_at`` stays NULL,
# ``actions`` stays empty), so the due-task and event-task queries can never
# return it.
MAX_ACTIONS = 5
MAX_PAYLOAD_BYTES = 32768
MAX_METADATA_BYTES = 8192
MAX_ATTEMPTS = 3
# ── Scheduled History state (Phase 3B) ──────────────────────────────────────
# ONE cumulative state per (owner_id, peer_id), owned by an ``ai_tasks`` row.
# ``deleted`` is a legacy repair status, never a target a normal write may set:
# it exists only so a stale row can be recognised and explicitly reused, not so
# it can silently block a new schedule for the same peer forever.
HISTORY_SCHEDULE_STATUSES = frozenset({"active", "paused", "completed", "failed", "expired", "deleted"})
HISTORY_SCHEDULE_WRITABLE_STATUSES = HISTORY_SCHEDULE_STATUSES - {"deleted"}
MAX_HISTORY_SUMMARY_BYTES = 32768
MAX_HISTORY_ERROR_BYTES = 2048
#: One bounded archive page. The repository never returns an unbounded set.
MAX_HISTORY_LIST_LIMIT = 100
DB_TIMEOUT = 10.0
# ── Todo steps (multi-step todos) ────────────────────────────────────────────
# A step belongs to exactly ONE todo (an ``ai_tasks`` row with
# ``schedule_type='todo'``) and is ordered inside it by ``position``. A step is
# NOT a task: it has no schedule, no action and no occurrence, so no scheduler
# query, occurrence path or Taskloom surface can ever reach one. The states are
# deliberately minimal — a step is still remaining, or it is completed.
STEP_STATUSES = frozenset({"active", "completed"})
# The two bounds the boundary enforces. The title bound mirrors
# ``ai_tasks.label``; the per-todo bound keeps a todo a by-hand list rather
# than a project plan, and ``MAX_STEPS_PER_ADD`` bounds ONE call (one panel
# message / one model request).
MAX_STEP_TITLE_CHARS = 256
MAX_STEPS_PER_TODO = 50
MAX_STEPS_PER_ADD = 20
# A step is addressed by its ORDINAL in position order (1-based), not by the
# raw ``position`` value: positions are never renumbered, so the ordinal is the
# contiguous, user-visible step number while ``position`` stays stable.
_TERMINAL_TASK_STATUSES = frozenset({"completed", "failed", "expired", "deleted"})
_TERMINAL_OCCURRENCE_STATUSES = frozenset({"succeeded", "failed", "cancelled", "expired"})
# Outcomes of a real (row-removing) task deletion. ``DELETION_DELETED`` is the
# only success; the caller must distinguish a missing task, a
# stale CAS version, and a degraded in-memory deletion from it.
DELETION_DELETED = "deleted"
DELETION_NOT_FOUND = "not_found"
DELETION_STALE = "stale"
# ``deleted`` is NOT a transition TARGET: deletion is a real row removal the
# repository performs (``delete_task``), never a lifecycle status write. The
# status stays in TASK_STATUSES so a pre-existing row that already carries it
# remains readable, and such a legacy row can only ever be updated to itself.
# ``completed -> active`` is the REOPEN edge, and it exists for one row kind
# only: a todo (``schedule_type='todo'``), whose lifecycle is active <->
# completed and which has no schedule to reschedule. It is deliberately NOT in
# this table: a completed SCHEDULED task stays terminal (resuming one would
# have to invent a new execution boundary for it), and that rule is enforced
# here — see ``_task_status_transition_allowed``.
_ALLOWED_TASK_TRANSITIONS = {"active": {"active", "paused", "completed", "failed", "expired"}, "paused": {"paused", "active"}, "completed": {"completed"}, "failed": {"failed"}, "expired": {"expired"}, "deleted": {"deleted"}}
# ── Durable questions (Part 3D) ─────────────────────────────────────────────
# A claimed occurrence may park on ``waiting_answer`` while its ONE question
# action waits for the owner's correlated reply. It is the ONE non-terminal
# status that is neither a retry nor a running action: no scheduler query,
# recovery rule, attempt count or claim CAS ever consumes it — the ONLY edge
# that leaves it is ``resume_waiting_for_answer`` (the CAS that consumes the
# correlated answer) and, in recovery, a bounded cancel path. Terminal
# occurrences and ``waiting_answer`` rows are excluded from every list the
# scheduler/recovery polls, exactly like succeeded/failed history.
_PARKED_ANSWER_STATUS = WAITING_ANSWER_STATUS

_ALLOWED_OCCURRENCE_TRANSITIONS = {
    "claimed": {"claimed", "running", "cancelled", "expired", "interrupted"},
    "running": {"running", "succeeded", "failed", "retry_pending", "cancelled", "interrupted", WAITING_ANSWER_STATUS},
    "retry_pending": {"retry_pending", "running", "failed", "cancelled", "interrupted"},
    "succeeded": {"succeeded"},
    "failed": {"failed"},
    "cancelled": {"cancelled"},
    "expired": {"expired"},
    "interrupted": {"interrupted", "retry_pending", "failed"},
    WAITING_ANSWER_STATUS: {WAITING_ANSWER_STATUS},
}


# Degraded-store reasons. ``unavailable`` is claimed ONLY when the failure is
# evidence the durable store could not be reached; a local OS resource
# shortage is recorded separately so no surface falsely reports a Supabase
# outage. Both remain degraded (non-durable): the read/write still happened
# through the shared in-memory fallback.
FALLBACK_REASON_UNAVAILABLE = "unavailable"
FALLBACK_REASON_LOCAL_RESOURCE = "local_resource"
# The provider refused the WHOLE project (egress quota exhausted). No request
# can succeed until the owner's plan changes, so the shared breaker suppresses
# them and the degraded reason says so instead of claiming a store outage.
FALLBACK_REASON_RESTRICTED = "restricted"
# errnos that mean THIS process/host could not acquire a resource (a blocking
# ``connect()`` auto-binding an ephemeral port, an exhausted fd table, an
# exhausted memory/route cache). They are transient local conditions and say
# nothing about the durable store's availability.
_LOCAL_RESOURCE_ERRNOS = frozenset(
    code for code in (
        getattr(errno, "EAGAIN", None),
        getattr(errno, "EWOULDBLOCK", None),
        getattr(errno, "EMFILE", None),
        getattr(errno, "ENFILE", None),
        getattr(errno, "ENOMEM", None),
        getattr(errno, "ENOBUFS", None),
    )
    if code
)

# Exactly one occurrence column is pure DIAGNOSTICS: ``preparation_metadata``
# stores the prepared-action audit record (and, for a single-action AI task, the
# durably prepared action). It is written on the same update that performs the
# real state transition, so a schema-cache drift on THIS column (live:
# PGRST204 "Could not find the 'preparation_metadata' column") would otherwise
# cost the durable status change itself. The transition is retried without an
# optional audit field when (and only when) the status really changes, so the
# durable state is persisted honestly and the dropped field is reported.
_OPTIONAL_OCCURRENCE_AUDIT_FIELDS = frozenset({"preparation_metadata"})
_UNKNOWN_COLUMN_RE = re.compile(r"could not find the '([^']+)' column", re.IGNORECASE)


def _missing_column(exc) -> str | None:
    """The column named by a PostgREST "column not found" error, if any."""
    seen: set[int] = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for text in (getattr(current, "message", None), str(current)):
            if isinstance(text, str):
                match = _UNKNOWN_COLUMN_RE.search(text)
                if match:
                    return match.group(1).strip()
        current = current.__cause__ or current.__context__
    return None


def _is_unknown_column_error(exc) -> bool:
    """True when the failure is PostgREST's unknown-column/PGRST204 error."""
    if _missing_column(exc) is not None:
        return True
    seen: set[int] = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if str(getattr(current, "code", "") or "").upper() == "PGRST204":
            return True
        current = current.__cause__ or current.__context__
    return False


def _drifted_optional_audit_field(exc, outgoing: dict) -> str | None:
    """The single optional audit field a schema-drift error refers to.

    Returns a key only when the error is a genuine unknown-column/PGRST204
    failure AND exactly one optional audit field is present in the update, so
    a drift on a REQUIRED column is never silently stripped.
    """
    if not _is_unknown_column_error(exc):
        return None
    present = [key for key in outgoing if key in _OPTIONAL_OCCURRENCE_AUDIT_FIELDS]
    return present[0] if len(present) == 1 else None


# A local OS resource failure is a transient condition of THIS process, and
# every incoming Telegram event would otherwise re-issue the same doomed
# Supabase HTTP call through ``list_event_tasks`` — one warning pair per event,
# against a resource that is already short. After such a failure the durable
# path is skipped for this BOUNDED window and the existing in-memory fallback
# (identical degraded semantics to the failure it replaces) is served instead,
# then the durable path is retried automatically. Bounded, deterministic,
# automatic expiry, cleared immediately by any successful durable operation —
# no retry loop, no second client, no global behaviour change.
_LOCAL_RESOURCE_COOLDOWN_SECONDS = 5.0

# A CONFIRMED HEALTHY durable empty answer is cached per owner for a short,
# bounded window so a quiet account does not issue one PostgREST request per
# incoming Telegram message. This is a NEGATIVE-only cache: a non-empty answer
# is never stored, so it can never become a second task authority. Every
# successful mutation that can change the active event-task set invalidates it
# write-through, and an in-flight empty read is discarded when a mutation
# intervened. Only durable empty reads are cached — a fallback/memory answer
# never is, and the cache is not consulted while the store is degraded or in
# the local-resource cooldown. The window can be longer than the poll-scale
# TTLs because correctness does not rest on it: the process-wide
# RepositoryManager holds ONE repository, so every write that can make an
# event task active or inactive passes through ``_invalidate_event_tasks``
# before any reader can observe a stale empty answer.
_EVENT_EMPTY_CACHE_TTL_SECONDS = 300.0
_EVENT_EMPTY_CACHE_MAX_OWNERS = 32
# Bounded owner-scoped next-run hint cache. The deadline is monotonic and the
# per-owner generation token is allocated from a process-local sequence so an
# unrelated owner's mutation can never invalidate another owner's hint or an
# in-flight fill. Only successful, healthy durable reads are stored.
_NEXT_RUN_HINT_CACHE_TTL_SECONDS = 300.0
_NEXT_RUN_HINT_CACHE_MAX_OWNERS = 32
# Bounded owner-scoped retry-hint cache and negative waiting-answer cache.
# Invalidation is membership-aware: the retry hint changes only when an
# occurrence enters/leaves retry_pending or changes retry_at while parked, and
# the waiting-answer negative cache changes only when an occurrence enters or
# leaves waiting_answer. Each cache has its own per-owner generation token so
# invalidating one cannot discard an in-flight fill of the other. Only healthy
# durable answers are cached; a degraded/failed read stays unknown so no due
# work is hidden.
_RETRY_HINT_CACHE_TTL_SECONDS = 300.0
_RETRY_HINT_CACHE_MAX_OWNERS = 32
_WAITING_ANSWER_EMPTY_TTL_SECONDS = 300.0
_WAITING_ANSWER_EMPTY_MAX_OWNERS = 32


class LocalResourceCooldown(RuntimeError):
    """Internal: the durable path is skipped inside one bounded cooldown window.

    Carries the truthful classification so a skipped call can never be
    re-classified as a store outage by the caller's degradation handler.
    """

    reason = FALLBACK_REASON_LOCAL_RESOURCE


def _classify_degradation(exc) -> str:
    """The truthful degradation reason for one failure (never collapsed).

    A cooldown-skipped call carries its classification on the exception, so a
    skipped operation is never reported as a Supabase outage.
    """
    reason = getattr(exc, "reason", None)
    if reason in (FALLBACK_REASON_LOCAL_RESOURCE, FALLBACK_REASON_RESTRICTED):
        return reason
    if _is_local_resource_failure(exc):
        return FALLBACK_REASON_LOCAL_RESOURCE
    from backend.db import restriction

    if restriction.is_restriction(exc):
        return FALLBACK_REASON_RESTRICTED
    return FALLBACK_REASON_UNAVAILABLE


# Bound on the exception-chain description logged once per episode. Six links
# cover the real shapes (ReadError < BlockingIOError(errno=11),
# RemoteProtocolError < ConnectionTerminated, ...) and keep the line bounded no
# matter how deep a library's chaining goes.
_MAX_CHAIN_LINKS = 6

# The transport phase, keyed by the exception class that carries it (httpx and
# httpcore use the same names for their mirrored classes). The phase names a
# transport STAGE, never a cause: it separates a read from a connect, a write, a
# pooled-connection wait, a peer/HTTP-2 termination and our own dispatch
# deadline without printing a single message byte.
_TRANSPORT_PHASE_BY_CLASS = {
    "ConnectError": "connect",
    "ConnectTimeout": "connect",
    "ReadError": "read",
    "ReadTimeout": "read",
    "WriteError": "write",
    "WriteTimeout": "write",
    "PoolTimeout": "pool",
    "RemoteProtocolError": "protocol",
    "ConnectionTerminated": "protocol",
    "OperationTimeoutError": "deadline",
    "TimeoutError": "deadline",
}


def _transport_phase(exc) -> str:
    """Which transport stage produced this failure (``unknown`` if none).

    Walks the same ``__cause__``/``__context__`` chain as the classifier, so a
    raw ``OSError`` wrapped by a transport error is still attributed to the
    wrapper that knows the stage.
    """
    seen: set[int] = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        phase = _TRANSPORT_PHASE_BY_CLASS.get(type(current).__name__)
        if phase is not None:
            return phase
        current = current.__cause__ or current.__context__
    return "unknown"


def _format_evidence_seconds(value) -> str:
    """A bounded seconds field for the once-per-episode diagnostic (``n/a``)."""
    if isinstance(value, (int, float)) and value >= 0:
        return f"{min(float(value), 86400.0):.1f}s"
    return "n/a"


def _describe_exception_chain(exc) -> str:
    """Bounded, secret-free description of a failure's exception chain.

    Class names and integer errno values only — never a message, URL, header
    or user data. The once-per-episode ``TASK_FALLBACK_CLASSIFIED`` line used to
    record just the outer type and its text, which cannot distinguish a socket
    READ that returned EAGAIN (``ReadError``) from a connect-phase failure
    (``ConnectError``), an fd shortage (a different errno), a read TIMEOUT
    (``ReadTimeout``, no errno) or a remote HTTP/2 termination
    (``RemoteProtocolError`` < ``ConnectionTerminated``). Naming the chain makes
    the next episode decidable without guessing from the message string.
    """
    parts: list[str] = []
    seen: set[int] = set()
    current = exc
    while current is not None and id(current) not in seen and len(parts) < _MAX_CHAIN_LINKS:
        seen.add(id(current))
        name = type(current).__name__
        code = getattr(current, "errno", None)
        parts.append(f"{name}(errno={code})" if isinstance(code, int) else name)
        current = current.__cause__ or current.__context__
    return "<".join(parts)


def _is_local_resource_failure(exc) -> bool:
    """True when a failure is a LOCAL resource shortage, not a store outage.

    ``httpx``/``httpcore`` wrap the raw ``OSError`` from the local socket
    layer in a transport error, so the whole ``__cause__``/``__context__``
    chain is walked. CPython raises ``RuntimeError`` (never an ``OSError``)
    when a thread cannot start, and this codebase spawns no subprocess, so an
    ``OSError`` carrying one of ``_LOCAL_RESOURCE_ERRNOS`` comes from the OS
    socket layer under the synchronous Supabase HTTP call — e.g. a blocking
    ``connect()`` with no free ephemeral port (EAGAIN).
    """
    seen: set[int] = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        code = getattr(current, "errno", None)
        if isinstance(code, int) and code in _LOCAL_RESOURCE_ERRNOS:
            return True
        current = current.__cause__ or current.__context__
    return False


def _now(): return datetime.now(timezone.utc)


class TaskRepositoryMappingError(ValueError):
    """A durable row was returned but could NOT be mapped/validated.

    This is a data/contract failure, never a transport failure: it must not
    enter the in-memory fallback path (which would misreport a Supabase outage
    and replace a successful query answer with an empty local one).
    """

    reason = "row_mapping_failed"


def _map_record(row, mapper, operation: str):
    """Map ONE durable row, classifying validation failures distinctly."""
    if not row:
        return None
    try:
        return mapper(row[0] if isinstance(row, list) else row)
    except asyncio.CancelledError:
        raise
    except (ValueError, TypeError, KeyError) as exc:
        raise TaskRepositoryMappingError(
            f"durable {operation} row could not be mapped: {type(exc).__name__}"
        ) from exc


def _map_rows(rows, mapper, operation: str) -> list:
    """Map a durable result set, classifying validation failures distinctly."""
    mapped = []
    for row in rows or []:
        record = _map_record(row, mapper, operation)
        if record is not None:
            mapped.append(record)
    return mapped


def _missing_model_routing_column(exc) -> bool:
    """True when the datastore itself says ai_tasks has no model_routing.

    Used only to report a MISSING MIGRATION honestly (never to silently drop
    the value): a task that names a model must not be stored without it.
    """
    return (_missing_column(exc) or "").strip().lower() == "model_routing"


def _is_duplicate_key_error(exc) -> bool:
    """True only for PostgreSQL's unique-violation code ``23505``."""
    seen: set[int] = set()
    current = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for attr in ("code", "pgcode"):
            if str(getattr(current, attr, "") or "").strip() == "23505":
                return True
        if isinstance(current, dict) and str(current.get("code") or "").strip() == "23505":
            return True
        for arg in getattr(current, "args", ()) or ():
            if isinstance(arg, dict) and str(arg.get("code") or "").strip() == "23505":
                return True
        current = current.__cause__ or current.__context__
    return False
def _copy(value): return copy.deepcopy(value)
def _json_bytes(value): return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())
def is_todo_schedule_type(value) -> bool:
    """True when a schedule_type names the unscheduled Todo kind."""
    return str(value or "").strip().casefold() == TODO_SCHEDULE_TYPE
def _task_status_transition_allowed(task, status) -> bool:
    """The table above, plus the ONE edge it cannot express: a todo reopens.

    ``completed -> active`` is granted to a ``schedule_type='todo'`` row only.
    Every other completed task keeps the terminal rule the table states, so a
    scheduled task can never be silently resumed into the scheduler.
    """
    if status in _ALLOWED_TASK_TRANSITIONS[task.status]:
        return True
    return task.status == "completed" and status == "active" and is_todo_schedule_type(task.schedule_type)
def _validate_json_payload(value, *, array=False, metadata=False, allow_empty_array=False):
    if array and (not isinstance(value, list) or not (0 if allow_empty_array else 1) <= len(value) <= MAX_ACTIONS): raise ValueError(("action payload must contain 0 through 5 actions" if allow_empty_array else "action payload must contain 1 through 5 actions"))
    if metadata and not isinstance(value, dict): raise ValueError("metadata must be an object")
    if _json_bytes(value) > (MAX_METADATA_BYTES if metadata else MAX_PAYLOAD_BYTES): raise ValueError("JSON payload exceeds its bounded size")
def _validate_task_input(data, *, require_event_scope: bool = False):
    if not isinstance(data.get("owner_id"), int): raise ValueError("owner_id must be an integer")
    if not isinstance(data.get("label"), str) or not data["label"].strip() or len(data["label"]) > 256: raise ValueError("label must be a nonblank bounded string")
    if data.get("status", "active") not in TASK_STATUSES: raise ValueError("invalid task status")
    if data.get("schedule_type") not in SCHEDULE_TYPES: raise ValueError("invalid schedule type")
    schedule_value = data.get("schedule")
    if isinstance(schedule_value, dict) and EVENT_SCOPE_KEY in schedule_value:
        raw_scope = schedule_value.get(EVENT_SCOPE_KEY)
        if raw_scope is not None and (isinstance(raw_scope, bool) or not isinstance(raw_scope, int) or raw_scope == 0):
            raise ValueError("event task chat scope must be a nonzero integer")
    event_scope = event_scope_chat_id(data.get("schedule"))
    if require_event_scope and data.get("schedule_type") == "event" and event_scope is None:
        raise ValueError("an event task requires its creation chat scope")
    if require_event_scope and data.get("schedule_type") != "event" and isinstance(schedule_value, dict) and EVENT_SCOPE_KEY in schedule_value:
        raise ValueError("task chat scope is only valid on an event task")
    todo = is_todo_schedule_type(data.get("schedule_type"))
    # A todo has no schedule, so it must never carry a due instant: the
    # scheduler only ever runs a row whose next_run_at is set, and letting a
    # todo hold one would make an unscheduled item executable. A scheduled
    # task keeps its mandatory 1-5 action payload; only a todo may store none
    # (never a fabricated placeholder action).
    if todo and data.get("next_run_at") is not None: raise ValueError("a todo has no schedule and therefore no next run")
    if not isinstance(data.get("timezone"), str) or not data["timezone"].strip() or len(data["timezone"]) > 128: raise ValueError("timezone must be a bounded nonblank string")
    if not isinstance(data.get("schedule"), dict): raise ValueError("schedule must be an object")
    if not isinstance(data.get("notification_destination"), dict): raise ValueError("notification destination must be an object")
    if data.get("ai_instruction") is not None: validate_ai_instruction(data["ai_instruction"])
    raw_routing = data.get("model_routing")
    if raw_routing not in (None, {}):
        from backend.ai.task_model_routing import TaskModelRoutingError, normalize_routing
        # STRUCTURE only: this validates BOTH a new definition (whose creation
        # path already proved the catalog pair) and a stored/updated row. A
        # stored live-only model must remain valid while the discovery cache is
        # empty, stale or curated.
        try: data["model_routing"] = normalize_routing(raw_routing, require_catalog=False)
        except TaskModelRoutingError as exc: raise ValueError(str(exc)) from exc
    _validate_json_payload(data.get("actions"), array=True, allow_empty_array=todo)
    if _json_bytes(data["schedule"]) > 16384 or _json_bytes(data["notification_destination"]) > 4096: raise ValueError("task JSON payload exceeds its bounded size")

def _guard_event_scope_update(current, updates, merged):
    """The persisted Event Task chat scope is immutable after creation."""
    if "event_chat_id" in updates:
        raise ValueError("event_chat_id is immutable after task creation")
    current_scope = event_scope_chat_id(getattr(current, "schedule", None))
    merged_schedule = merged.get("schedule")
    merged_scope = event_scope_chat_id(merged_schedule)
    current_event = str(getattr(current, "schedule_type", "") or "") == "event"
    merged_event = str(merged.get("schedule_type") or "") == "event"
    if "schedule" in updates:
        if current_scope is not None:
            if merged_scope is not None and merged_scope != current_scope:
                raise ValueError("event task chat scope is immutable")
            if merged_scope is None:
                preserved = dict(merged_schedule or {})
                preserved[EVENT_SCOPE_KEY] = current_scope
                updates["schedule"] = preserved
                merged["schedule"] = preserved
                merged_scope = current_scope
        elif merged_scope is not None and not merged_event:
            raise ValueError("task chat scope is only valid on an event task")
    if merged_event:
        if current_scope is None:
            if "schedule_type" in updates or "schedule" in updates:
                raise ValueError("an event task needs its creation chat scope before its definition can be edited")
        elif merged_scope != current_scope:
            raise ValueError("event task chat scope is immutable")
    elif current_event and not merged_event:
        # Leaving the event schedule type is allowed; the preserved scope stays
        # in the stored schedule so returning to event never needs a new guess.
        pass

def _validate_occurrence_input(data):
    if not isinstance(data.get("owner_id"), int): raise ValueError("owner_id must be an integer")
    if not isinstance(data.get("occurrence_key"), str) or not data["occurrence_key"].strip() or len(data["occurrence_key"]) > 256: raise ValueError("occurrence_key must be a bounded nonblank string")
    if not isinstance(data.get("definition_version"), int) or data["definition_version"] < 1: raise ValueError("definition_version must be positive")
    if data.get("status", "claimed") not in OCCURRENCE_STATUSES: raise ValueError("invalid occurrence status")
    if not isinstance(data.get("model_routing", {}), dict): raise ValueError("model_routing must be an object")
    if not isinstance(data.get("attempt", 1), int) or not 1 <= data.get("attempt", 1) <= MAX_ATTEMPTS: raise ValueError("attempt must be between 1 and 3")
    if data.get("preparation_metadata") is not None:
        _validate_json_payload(data["preparation_metadata"], metadata=True)
        preparation = data["preparation_metadata"]
        if preparation and set(preparation) != {"kind", "definition_version", "prepared_at", "action"}:
            raise ValueError("invalid preparation metadata fields")
        if preparation:
            if preparation.get("kind") != "prepared_action":
                raise ValueError("invalid preparation metadata kind")
            if not isinstance(preparation.get("definition_version"), int) or preparation["definition_version"] < 1:
                raise ValueError("invalid preparation definition version")
            if not isinstance(preparation.get("prepared_at"), str) or not preparation["prepared_at"].strip():
                raise ValueError("invalid preparation timestamp")
            validate_prepared_action(preparation.get("action"))
    _validate_json_payload(data.get("action_snapshot"), array=True); _validate_json_payload(data.get("error_metadata", {}), metadata=True); _validate_json_payload(data.get("result_metadata", {}), metadata=True)
    if data.get("status") == "retry_pending" and data.get("retry_at") is None: raise ValueError("retry_pending requires retry_at")
    if data.get("status") == WAITING_ANSWER_STATUS:
        record = data.get("result_metadata")
        pending = (record or {}).get(PENDING_QUESTION_KEY) if isinstance(record, dict) else None
        if not pending:
            raise ValueError("waiting_answer requires a pending_question record")
        try:
            validate_pending_question(pending)
        except ValueError as exc:
            raise ValueError(f"invalid pending question record: {exc}") from exc
def normalize_step_title(value) -> str:
    """The owner's own words for a step, whitespace-collapsed and bounded.

    Shared by BOTH boundaries that store a step title (creating a todo with its
    steps, and adding or renaming one later), so a step title can never be
    stored in two different forms. A blank or over-long title is rejected here
    instead of being stored as a placeholder.
    """
    text = " ".join(str(value or "").split())
    if not text or len(text) > MAX_STEP_TITLE_CHARS: raise ValueError(f"a step needs a title of at most {MAX_STEP_TITLE_CHARS} characters")
    return text
def _validate_step_input(data):
    if not isinstance(data.get("owner_id"), int): raise ValueError("owner_id must be an integer")
    if not isinstance(data.get("task_id"), int) or data["task_id"] <= 0: raise ValueError("task_id must be a positive integer")
    if not isinstance(data.get("position"), int) or data["position"] <= 0: raise ValueError("position must be positive")
    title = data.get("title")
    if not isinstance(title, str) or not title.strip() or len(title) > MAX_STEP_TITLE_CHARS: raise ValueError("a step needs a nonblank bounded title")
    if data.get("status", "active") not in STEP_STATUSES: raise ValueError("invalid step status")
    if not isinstance(data.get("version", 1), int) or data["version"] < 1: raise ValueError("version must be positive")
def _parse_dt(value):
    if value is None or (not isinstance(value, datetime) and not str(value).strip()): return None
    if isinstance(value, datetime): parsed = value
    else:
        try: parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError): return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
def _serialize(value): return value.isoformat() if isinstance(value, datetime) else value


def _matching_task(task, owner_id, task_id):
    """Prove a caller-supplied task IS this owner's task.

    The caller loaded the row in the SAME operation moments earlier, so a
    mismatch is a programming error — never a licence to read or write another
    owner's row. Passing the already-loaded record removes a duplicate
    ``ai_tasks`` read without changing the CAS guard the write still applies.
    """
    if getattr(task, "id", None) != task_id or getattr(task, "owner_id", None) != owner_id:
        raise ValueError("task does not match the requested identity")
    return task


def _matching_occurrence(occurrence, owner_id, task_id, occurrence_key):
    """Prove a caller-supplied occurrence IS the exact row being addressed."""
    if (
        getattr(occurrence, "owner_id", None) != owner_id
        or getattr(occurrence, "task_id", None) != task_id
        or getattr(occurrence, "occurrence_key", None) != occurrence_key
    ):
        raise ValueError("occurrence does not match the requested identity")
    return occurrence

@dataclass
class TaskDeletionResult:
    """Outcome of a real (row-removing) task deletion.

    ``outcome`` distinguishes a durable removal from a missing task, a stale
    CAS version, and a degraded deletion. ``fallback_backend`` is set exactly
    when the mutation happened in the shared in-memory fallback — mirroring
    ``create_task``/``update_task``: such a deletion is never durable.
    """
    outcome: str; task_id: int; task: TaskRecord | None = None; fallback_backend: str = ""; fallback_reason: str = ""
    @property
    def deleted(self) -> bool: return self.outcome == DELETION_DELETED
    @property
    def durable(self) -> bool: return self.deleted and not self.fallback_backend

@dataclass
class TaskRecord:
    id: int; owner_id: int; label: str; schedule_type: str; schedule: dict[str, Any]; timezone: str; actions: list[dict[str, Any]]; notification_destination: dict[str, Any]; status: str = "active"; version: int = 1; next_run_at: datetime | None = None; created_at: datetime = field(default_factory=_now); updated_at: datetime = field(default_factory=_now); terminal_at: datetime | None = None; ai_instruction: str | None = None; model_routing: dict[str, Any] = field(default_factory=dict); event_chat_id: int | None = None
    def as_dict(self): return _copy(self.__dict__)
@dataclass
class OccurrenceRecord:
    id: int; task_id: int; owner_id: int; occurrence_key: str; definition_version: int; action_snapshot: list[dict[str, Any]]; scheduled_for: datetime; attempt: int = 1; status: str = "claimed"; claimed_at: datetime | None = None; started_at: datetime | None = None; finished_at: datetime | None = None; retry_at: datetime | None = None; error_metadata: dict[str, Any] = field(default_factory=dict); result_metadata: dict[str, Any] = field(default_factory=dict); created_at: datetime = field(default_factory=_now); updated_at: datetime = field(default_factory=_now); preparation_metadata: dict[str, Any] = field(default_factory=dict); model_routing: dict[str, Any] = field(default_factory=dict)
    def as_dict(self): return _copy(self.__dict__)
@dataclass
class TodoStepRecord:
    """One ordered step of ONE todo (never a task of its own)."""
    id: int; task_id: int; owner_id: int; position: int; title: str; status: str = "active"; version: int = 1; completed_at: datetime | None = None; created_at: datetime = field(default_factory=_now); updated_at: datetime = field(default_factory=_now)
    def as_dict(self): return _copy(self.__dict__)
    @property
    def completed(self) -> bool: return self.status == "completed"

@dataclass
class HistoryScheduleRecord:
    """The ONE durable cumulative History state for an owner and peer.

    ``baseline_cursor`` is immutable after creation. ``scanned_cursor`` and
    ``summarized_cursor`` are exclusive lower bounds and are monotonic; every
    accepted write bumps ``version`` (the CAS token), while only a successful
    summary commit or explicit reset bumps ``revision``.
    """
    id: int; task_id: int; owner_id: int; peer_id: int; status: str = "active"; baseline_cursor: int = 0; scanned_cursor: int = 0; summarized_cursor: int = 0; summary: str = ""; revision: int = 0; version: int = 1; last_error: str = ""; last_error_at: datetime | None = None; last_committed_at: datetime | None = None; created_at: datetime = field(default_factory=_now); updated_at: datetime = field(default_factory=_now)
    def as_dict(self): return _copy(self.__dict__)

def _bounded_text(value, limit: int, field_name: str) -> str:
    if not isinstance(value, str): raise ValueError(f"{field_name} must be text")
    if len(value.encode("utf-8")) > limit: raise ValueError(f"{field_name} exceeds {limit} UTF-8 bytes")
    return value
def _cursor_value(value, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field_name} must be a nonnegative integer")
    return value


def _history_list_bounds(limit, offset) -> tuple[int, int]:
    """Validate one bounded, deterministic page request."""
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_HISTORY_LIST_LIMIT:
        raise ValueError(f"limit must be an integer between 1 and {MAX_HISTORY_LIST_LIMIT}")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError("offset must be a nonnegative integer")
    return limit, offset


def _validate_history_schedule_input(data):
    """Validate one complete row/payload before it can be stored or returned."""
    for key in ("task_id", "owner_id"):
        if isinstance(data.get(key), bool) or not isinstance(data.get(key), int) or data[key] <= 0:
            raise ValueError(f"{key} must be a positive integer")
    if isinstance(data.get("peer_id"), bool) or not isinstance(data.get("peer_id"), int) or data["peer_id"] == 0:
        raise ValueError("peer_id must be a nonzero integer")
    baseline = _cursor_value(data.get("baseline_cursor", 0), "baseline_cursor")
    scanned = _cursor_value(data.get("scanned_cursor", 0), "scanned_cursor")
    summarized = _cursor_value(data.get("summarized_cursor", 0), "summarized_cursor")
    if not (baseline <= summarized <= scanned):
        raise ValueError("cursors must satisfy baseline <= summarized <= scanned")
    if data.get("status") not in HISTORY_SCHEDULE_STATUSES:
        raise ValueError("invalid history schedule status")
    _bounded_text(data.get("summary", ""), MAX_HISTORY_SUMMARY_BYTES, "summary")
    _bounded_text(data.get("last_error", ""), MAX_HISTORY_ERROR_BYTES, "last_error")
    if isinstance(data.get("revision"), bool) or not isinstance(data.get("revision", 0), int) or data["revision"] < 0:
        raise ValueError("revision must be a nonnegative integer")
    if isinstance(data.get("version"), bool) or not isinstance(data.get("version"), int) or data["version"] <= 0:
        raise ValueError("version must be a positive integer")
    error_at = data.get("last_error_at")
    if (data.get("last_error", "") == "") != (error_at is None):
        raise ValueError("last_error and last_error_at must be set together")

def _history_schedule_from_row(row):
    value = {"status": "active", "baseline_cursor": 0, "scanned_cursor": 0, "summarized_cursor": 0, "summary": "", "revision": 0, "version": 1, "last_error": "", "last_error_at": None, "last_committed_at": None, "created_at": None, "updated_at": None, **row}
    value["id"] = int(value["id"]); value["task_id"] = int(value["task_id"]); value["owner_id"] = int(value["owner_id"]); value["peer_id"] = int(value["peer_id"])
    value["baseline_cursor"] = int(value["baseline_cursor"]); value["scanned_cursor"] = int(value["scanned_cursor"]); value["summarized_cursor"] = int(value["summarized_cursor"])
    value["revision"] = int(value["revision"]); value["version"] = int(value["version"])
    for key in ("last_error_at", "last_committed_at", "created_at", "updated_at"): value[key] = _parse_dt(value[key])
    _validate_history_schedule_input(value)
    return HistoryScheduleRecord(**{key: value[key] for key in HistoryScheduleRecord.__dataclass_fields__})

def _task_from_row(row):
    value = {**row, "id": int(row["id"]), "owner_id": int(row["owner_id"]), "version": int(row.get("version", 1))}
    value.setdefault("ai_instruction", None)
    value["model_routing"] = dict(value.get("model_routing") or {})
    for key in ("created_at", "updated_at", "next_run_at", "terminal_at"): value[key] = _parse_dt(value.get(key))
    value["schedule"] = dict(value.get("schedule") or {}); value["event_chat_id"] = event_scope_chat_id(value["schedule"]); value["actions"] = list(value.get("actions") or []); value["notification_destination"] = dict(value.get("notification_destination") or {}); _validate_task_input(value)
    return TaskRecord(**{key: value[key] for key in TaskRecord.__dataclass_fields__})
def _occurrence_from_row(row):
    value = {**row, "id": int(row["id"]), "task_id": int(row["task_id"]), "owner_id": int(row["owner_id"]), "definition_version": int(row["definition_version"]), "attempt": int(row.get("attempt", 1)), "status": row.get("status", "claimed")}
    for key in ("scheduled_for", "claimed_at", "started_at", "finished_at", "retry_at", "created_at", "updated_at"): value[key] = _parse_dt(value.get(key))
    value["action_snapshot"] = list(value.get("action_snapshot") or []); value["error_metadata"] = dict(value.get("error_metadata") or {}); value["result_metadata"] = dict(value.get("result_metadata") or {}); value["preparation_metadata"] = dict(value.get("preparation_metadata") or {}); value["model_routing"] = dict(value.get("model_routing") or {}); _validate_occurrence_input(value)
    return OccurrenceRecord(**{key: value[key] for key in OccurrenceRecord.__dataclass_fields__})

def _step_from_row(row):
    value = {**row, "id": int(row["id"]), "task_id": int(row["task_id"]), "owner_id": int(row["owner_id"]), "position": int(row["position"]), "version": int(row.get("version", 1)), "status": row.get("status", "active")}
    for key in ("completed_at", "created_at", "updated_at"): value[key] = _parse_dt(value.get(key))
    _validate_step_input(value)
    return TodoStepRecord(**{key: value[key] for key in TodoStepRecord.__dataclass_fields__})

HISTORY_UNAVAILABLE_MESSAGE = (
    "durable History storage is unavailable; process memory is not a durable "
    "History checkpoint"
)


class HistoryStorageUnavailable(RuntimeError):
    """The durable History store could not confirm an operation.

    History checkpoints are durable state: the approved Phase 3A/3B contract is
    durable-only. When the store is unavailable (outage, timeout, unapplied
    migration) the operation must FAIL CLOSED. Substituting the in-memory
    repository would turn a supposedly durable checkpoint into volatile process
    memory and report success for a write no restart can see.

    ``InMemoryTaskRepository`` remains available as an explicitly injected test
    fake, never as a production substitute.
    """


class TaskRepository:
    #: True only for a store whose History rows survive process restart. The
    #: owner wizard checks this capability before creating a History schedule;
    #: an in-memory test fake must opt in explicitly, and a production fallback
    #: can never claim a durable checkpoint.
    supports_durable_history = False
    async def create_task(self, owner_id, data): raise NotImplementedError
    async def get_task(self, owner_id, task_id): raise NotImplementedError
    async def list_tasks(self, owner_id): raise NotImplementedError
    async def list_due_tasks(self, owner_id, now, limit=10): raise NotImplementedError
    async def list_event_tasks(self, owner_id, limit=10): raise NotImplementedError
    async def update_task(self, owner_id, task_id, expected_version, updates): raise NotImplementedError
    async def advance_next_run(self, owner_id, task_id, expected_version, next_run_at): raise NotImplementedError
    async def transition_task(self, owner_id, task_id, status, expected_version=None): raise NotImplementedError
    async def delete_task(self, owner_id, task_id, expected_version): raise NotImplementedError
    # Scheduled History: ONE cumulative state per owner+peer. These are
    # repository primitives only; no scheduler or executor calls them in Phase 3B.
    async def create_history_schedule(self, owner_id, task_id, peer_id, *, baseline_cursor=0): raise NotImplementedError
    async def get_history_schedule(self, owner_id, task_id): raise NotImplementedError
    async def get_history_schedule_by_peer(self, owner_id, peer_id): raise NotImplementedError
    async def list_history_schedules(self, owner_id, *, limit=6, offset=0): raise NotImplementedError
    async def commit_history_success(self, owner_id, peer_id, *, expected_version, summary, scanned_cursor, summarized_cursor, status=None): raise NotImplementedError
    async def advance_history_scan(self, owner_id, peer_id, *, expected_version, scanned_cursor): raise NotImplementedError
    async def record_history_failure(self, owner_id, peer_id, *, expected_version, error, status=None): raise NotImplementedError
    async def reset_history_summary(self, owner_id, peer_id, *, expected_version): raise NotImplementedError
    async def create_occurrence(self, owner_id, data, *, task=None): raise NotImplementedError
    async def get_occurrence(self, owner_id, task_id, occurrence_key): raise NotImplementedError
    async def list_occurrences(self, owner_id, task_id=None, limit=100): raise NotImplementedError
    async def list_recoverable_occurrences(self, owner_id, limit=100): raise NotImplementedError
    async def list_due_retry_occurrences(self, owner_id, now, limit=10): raise NotImplementedError
    async def retry_hint_state(self, owner_id):
        """``(hint, known)`` for repositories without a state-aware read.

        Unknown keeps the scheduler's due-retry query intact; a repository
        that can prove the earliest retry_pending instant overrides this.
        """
        return None, False
    async def list_waiting_answer_occurrences(self, owner_id, limit=10): raise NotImplementedError
    async def resume_waiting_for_answer(
        self, owner_id, task_id, occurrence_key, *, answer, answer_metadata
    ): raise NotImplementedError
    async def claim_occurrence(self, owner_id, task_id, occurrence_key, *, occurrence=None): raise NotImplementedError
    async def transition_occurrence(self, owner_id, task_id, occurrence_key, status, *, current=None, **updates): raise NotImplementedError
    async def next_run_hint(self, owner_id): raise NotImplementedError
    async def next_run_hint_state(self, owner_id):
        """``(hint, known)`` for repositories without a state-aware read.

        A non-None boundary preserves the old skip behavior; ``None`` stays
        unknown so the scheduler still queries due tasks.
        """
        hint = await self.next_run_hint(owner_id)
        return hint, hint is not None
    async def discard_unstarted_occurrences(self, owner_id, task_id, reference): raise NotImplementedError
    # Todo steps: the ordered children of ONE todo. ``create_steps`` appends the
    # whole list or nothing, and every mutation is owner-scoped and CAS-guarded
    # on the STEP's own version (a step is not the todo, so a step edit never
    # invalidates the todo's version — and vice versa).
    async def create_steps(self, owner_id, task_id, titles): raise NotImplementedError
    async def list_steps(self, owner_id, task_id): raise NotImplementedError
    async def get_step(self, owner_id, step_id): raise NotImplementedError
    async def update_step(self, owner_id, step_id, expected_version, updates): raise NotImplementedError
    async def delete_step(self, owner_id, step_id, expected_version): raise NotImplementedError

class InMemoryTaskRepository(TaskRepository):
    def __init__(self, id_floor: int = 0):
        self._tasks={}; self._occurrences={}; self._steps={}; self._history_schedules={}; self._next_history_schedule_id=1; self._next_occurrence_id=1; self._next_step_id=1
        # Provisional task ids start above ``id_floor``: when this repository
        # acts as the degraded store beside Supabase it must never reuse an id
        # the durable PostgreSQL sequence already issued, nor restart its
        # numbering at 1 while durable tasks exist.
        self._id_floor=max(0, int(id_floor)); self._next_task_id=self._id_floor+1
    def never_issue_ids_below(self, highest_durable_id: int) -> None:
        """Raise the provisional id floor above a durable id.

        PostgreSQL ``bigserial`` stays the only durable id allocator: this
        floor is applied to the degraded in-memory store only, so a memory
        task can never be handed an id the durable sequence already used.
        """
        floor=max(0, int(highest_durable_id))
        if floor>self._id_floor: self._id_floor=floor
        if self._next_task_id<=self._id_floor: self._next_task_id=self._id_floor+1
    async def create_task(self, owner_id, data):
        payload={**data,"owner_id":owner_id}; _validate_task_input(payload, require_event_scope=True); r=TaskRecord(self._next_task_id,owner_id,payload["label"].strip(),payload["schedule_type"],_copy(payload["schedule"]),payload["timezone"].strip(),_copy(payload["actions"]),_copy(payload["notification_destination"]),payload.get("status","active"),1,payload.get("next_run_at"),ai_instruction=payload.get("ai_instruction"),model_routing=_copy(payload.get("model_routing") or {}),event_chat_id=event_scope_chat_id(payload.get("schedule"))); self._tasks[r.id]=r; self._next_task_id+=1; return _copy(r)
    async def get_task(self, owner_id, task_id):
        r=self._tasks.get(task_id); return _copy(r) if r and r.owner_id==owner_id else None
    async def list_tasks(self, owner_id): return [_copy(r) for r in self._tasks.values() if r.owner_id==owner_id]
    async def list_due_tasks(self, owner_id, now, limit=10):
        ref=_parse_dt(now); return sorted([_copy(r) for r in self._tasks.values() if r.owner_id==owner_id and r.status=="active" and r.next_run_at is not None and r.next_run_at<=ref], key=lambda r:(r.next_run_at,r.id))[:max(0,limit)]
    async def next_run_hint(self, owner_id):
        """Earliest boundary among the owner's active tasks, or None.

        Advisory only (the wake loop bounds its own sleep), but it must never
        HIDE a due task: a boundary already in the past is returned too, so a
        scheduler that skips its due-task query on a future hint can never
        skip over overdue work. This matches the durable query.
        """
        upcoming=[r.next_run_at for r in self._tasks.values() if r.owner_id==owner_id and r.status=="active" and r.next_run_at is not None]
        return min(upcoming) if upcoming else None
    async def next_run_hint_state(self, owner_id):
        return await self.next_run_hint(owner_id), True
    async def discard_unstarted_occurrences(self, owner_id, task_id, reference):
        """Remove the task's FUTURE, never-started occurrences.

        Used by the definition-edit path: an unstarted (`claimed`, not yet
        due) occurrence carries the OLD definition_version/action_snapshot,
        so it must not execute after the task was edited. Started/terminal
        occurrences are history and are never touched.
        """
        ref=_parse_dt(reference)
        removed=[k for k,occ in self._occurrences.items() if occ.owner_id==owner_id and occ.task_id==task_id and occ.status=="claimed" and occ.scheduled_for is not None and ref is not None and occ.scheduled_for>ref]
        for key in removed: del self._occurrences[key]
        return len(removed)
    async def list_event_tasks(self, owner_id, limit=10):
        return sorted([_copy(r) for r in self._tasks.values() if r.owner_id==owner_id and r.status=="active" and r.schedule_type=="event"], key=lambda r:r.id)[:max(0,limit)]
    async def update_task(self, owner_id, task_id, expected_version, updates):
        r=self._tasks.get(task_id)
        if not r or r.owner_id!=owner_id or r.version!=expected_version:return None
        if updates.get("status") and not _task_status_transition_allowed(r,updates["status"]):raise ValueError("invalid task status transition")
        merged=r.as_dict();merged.update(updates);merged["owner_id"]=owner_id;_guard_event_scope_update(r, updates, merged);_validate_task_input(merged)
        for k in ("label","schedule_type","schedule","timezone","actions","notification_destination","status","next_run_at","ai_instruction","model_routing"):setattr(r,k,_copy(merged.get(k,getattr(r,k))))
        r.event_chat_id=event_scope_chat_id(merged.get("schedule"))
        r.version+=1;r.updated_at=_now()
        if r.status in _TERMINAL_TASK_STATUSES and r.terminal_at is None:r.terminal_at=r.updated_at
        return _copy(r)
    async def advance_next_run(self, owner_id, task_id, expected_version, next_run_at): return await self.update_task(owner_id,task_id,expected_version,{"next_run_at":next_run_at})
    async def transition_task(self, owner_id, task_id, status, expected_version=None):
        r=await self.get_task(owner_id,task_id)
        if not r:return None
        if status not in TASK_STATUSES or not _task_status_transition_allowed(r,status):raise ValueError("invalid task status transition")
        return await self.update_task(owner_id,task_id,expected_version if expected_version is not None else r.version,{"status":status})
    async def delete_task(self, owner_id, task_id, expected_version):
        r=self._tasks.get(task_id)
        if not r or r.owner_id!=owner_id:return TaskDeletionResult(DELETION_NOT_FOUND,task_id)
        if r.version!=expected_version:return TaskDeletionResult(DELETION_STALE,task_id,task=_copy(r))
        del self._tasks[task_id]
        # Occurrences are the task's children (ai_task_occurrences.task_id is
        # ON DELETE RESTRICT): they go with the row they belong to, exactly as
        # the durable store must delete them before it can remove the task.
        for key in [k for k,occ in self._occurrences.items() if occ.task_id==task_id and occ.owner_id==owner_id]: del self._occurrences[key]
        # Steps are the todo's OWN children (todo_steps.task_id is
        # ON DELETE CASCADE): the durable store removes them in the same
        # statement, so the degraded store mirrors that exactly — no step row
        # may outlive the todo it belongs to.
        for key in [k for k,step in self._steps.items() if step.task_id==task_id and step.owner_id==owner_id]: del self._steps[key]
        # Scheduled History state is the task's child too
        # (history_schedules.task_id is ON DELETE CASCADE): no state outlives
        # the task that owns it.
        for key in [k for k,state in self._history_schedules.items() if state.task_id==task_id and state.owner_id==owner_id]: del self._history_schedules[key]
        return TaskDeletionResult(DELETION_DELETED,task_id,task=_copy(r))
    async def create_history_schedule(self, owner_id, task_id, peer_id, *, baseline_cursor=0):
        task=self._tasks.get(int(task_id)) if isinstance(task_id,int) else None
        if not task or task.owner_id!=owner_id: raise ValueError("task not found for owner")
        baseline=_cursor_value(baseline_cursor,"baseline_cursor")
        now=_now(); key=(owner_id,int(peer_id))
        existing=self._history_schedules.get(key)
        if existing is not None:
            if existing.status!="deleted": return None
            existing.task_id=int(task_id); existing.status="active"; existing.baseline_cursor=baseline
            existing.scanned_cursor=baseline; existing.summarized_cursor=baseline; existing.summary=""
            existing.revision+=1; existing.version+=1; existing.last_error=""; existing.last_error_at=None
            existing.last_committed_at=None; existing.updated_at=now
            _validate_history_schedule_input(existing.as_dict())
            return _copy(existing)
        record_id=self._next_history_schedule_id
        payload={"id":record_id,"task_id":int(task_id),"owner_id":owner_id,"peer_id":int(peer_id),"status":"active","baseline_cursor":baseline,"scanned_cursor":baseline,"summarized_cursor":baseline,"summary":"","revision":0,"version":1,"last_error":"","last_error_at":None,"last_committed_at":None,"created_at":now,"updated_at":now}
        _validate_history_schedule_input(payload)
        record=HistoryScheduleRecord(**payload); self._history_schedules[key]=record; self._next_history_schedule_id+=1
        return _copy(record)
    async def get_history_schedule(self, owner_id, task_id):
        rows=sorted((r for r in self._history_schedules.values() if r.owner_id==owner_id and r.task_id==int(task_id)),key=lambda r:r.id)
        occurrence_trace(
            "repository_read_result", operation="get_history_schedule",
            outcome="found" if rows else "missing",
            version=rows[0].version if rows else "-",
            status=rows[0].status if rows else "-",
        )
        return _copy(rows[0]) if rows else None
    async def get_history_schedule_by_peer(self, owner_id, peer_id):
        r=self._history_schedules.get((owner_id,int(peer_id)))
        return _copy(r) if r else None
    async def list_history_schedules(self, owner_id, *, limit=6, offset=0):
        """Deterministic owner-scoped page of live History states.

        A legacy ``deleted`` row is a repair placeholder, not a checkpoint, so
        it can never appear as an archive entry.
        """
        limit,offset=_history_list_bounds(limit,offset)
        rows=sorted(
            (r for r in self._history_schedules.values() if r.owner_id==owner_id and r.status!="deleted"),
            key=lambda r:r.id,
        )
        return [_copy(r) for r in rows[offset:offset+limit]]
    async def commit_history_success(self, owner_id, peer_id, *, expected_version, summary, scanned_cursor, summarized_cursor, status=None):
        r=self._history_schedules.get((owner_id,int(peer_id)))
        if r is None:
            occurrence_trace(
                "repository_cas_result", operation="commit_history_success",
                outcome="missing", expected_version=expected_version,
            )
            return None
        if r.version!=expected_version:
            occurrence_trace(
                "repository_cas_result", operation="commit_history_success",
                outcome="stale", expected_version=expected_version,
                row_version=r.version,
            )
            return None
        _bounded_text(summary,MAX_HISTORY_SUMMARY_BYTES,"summary")
        scanned=_cursor_value(scanned_cursor,"scanned_cursor"); summarized=_cursor_value(summarized_cursor,"summarized_cursor")
        target=r.status if status is None else status
        if target not in HISTORY_SCHEDULE_WRITABLE_STATUSES: raise ValueError("invalid history schedule status")
        if not summary.strip() and summary != r.summary: raise ValueError("an empty summary cannot replace the previous summary")
        if scanned<r.scanned_cursor or summarized<r.summarized_cursor: raise ValueError("history cursors are monotonic")
        if not (r.baseline_cursor<=summarized<=scanned): raise ValueError("cursors must satisfy baseline <= summarized <= scanned")
        now=_now(); r.summary=summary; r.scanned_cursor=scanned; r.summarized_cursor=summarized
        r.status=target; r.revision+=1; r.version+=1; r.last_error=""; r.last_error_at=None
        r.last_committed_at=now; r.updated_at=now
        occurrence_trace(
            "repository_cas_result", operation="commit_history_success",
            outcome="committed", old_version=expected_version,
            new_version=r.version, old_revision=r.revision-1,
            new_revision=r.revision,
        )
        return _copy(r)
    async def advance_history_scan(self, owner_id, peer_id, *, expected_version, scanned_cursor):
        """Advance ONLY the scanned cursor under the CAS version.

        A safe-skip batch (media-only or AI-provenance messages) is progress in
        coverage, not a content revision: summary, summarized_cursor,
        revision, last_committed_at and failure metadata are untouched.
        """
        r=self._history_schedules.get((owner_id,int(peer_id)))
        if r is None:
            occurrence_trace(
                "repository_cas_result", operation="advance_history_scan",
                outcome="missing", expected_version=expected_version,
            )
            return None
        if r.version!=expected_version:
            occurrence_trace(
                "repository_cas_result", operation="advance_history_scan",
                outcome="stale", expected_version=expected_version,
                row_version=r.version,
            )
            return None
        scanned=_cursor_value(scanned_cursor,"scanned_cursor")
        if scanned<r.scanned_cursor: raise ValueError("history cursors are monotonic")
        if not (r.baseline_cursor<=r.summarized_cursor<=scanned): raise ValueError("cursors must satisfy baseline <= summarized <= scanned")
        r.scanned_cursor=scanned; r.version+=1; r.updated_at=_now()
        _validate_history_schedule_input(r.as_dict())
        occurrence_trace(
            "repository_cas_result", operation="advance_history_scan",
            outcome="committed", old_version=expected_version,
            new_version=r.version, revision_unchanged=True,
        )
        return _copy(r)
    async def record_history_failure(self, owner_id, peer_id, *, expected_version, error, status=None):
        r=self._history_schedules.get((owner_id,int(peer_id)))
        if r is None:
            occurrence_trace(
                "repository_cas_result", operation="record_history_failure",
                outcome="missing", expected_version=expected_version,
            )
            return None
        if r.version!=expected_version:
            occurrence_trace(
                "repository_cas_result", operation="record_history_failure",
                outcome="stale", expected_version=expected_version,
                row_version=r.version,
            )
            return None
        _bounded_text(error,MAX_HISTORY_ERROR_BYTES,"last_error")
        if not error.strip(): raise ValueError("a failure needs a nonblank error")
        target=r.status if status is None else status
        if target not in HISTORY_SCHEDULE_WRITABLE_STATUSES: raise ValueError("invalid history schedule status")
        now=_now(); r.last_error=error; r.last_error_at=now; r.status=target; r.version+=1; r.updated_at=now
        occurrence_trace(
            "repository_cas_result", operation="record_history_failure",
            outcome="recorded", old_version=expected_version,
            new_version=r.version, revision_unchanged=True,
        )
        return _copy(r)
    async def reset_history_summary(self, owner_id, peer_id, *, expected_version):
        r=self._history_schedules.get((owner_id,int(peer_id)))
        if r is None:
            occurrence_trace(
                "repository_cas_result", operation="reset_history_summary",
                outcome="missing", expected_version=expected_version,
            )
            return None
        if r.version!=expected_version:
            occurrence_trace(
                "repository_cas_result", operation="reset_history_summary",
                outcome="stale", expected_version=expected_version,
                row_version=r.version,
            )
            return None
        now=_now(); r.summary=""; r.summarized_cursor=r.scanned_cursor; r.revision+=1; r.version+=1
        r.last_error=""; r.last_error_at=None; r.last_committed_at=now; r.updated_at=now
        occurrence_trace(
            "repository_cas_result", operation="reset_history_summary",
            outcome="committed", old_version=expected_version,
            new_version=r.version, old_revision=r.revision-1,
            new_revision=r.revision,
        )
        return _copy(r)
    async def create_occurrence(self, owner_id, data, *, task=None):
        payload={**data,"owner_id":owner_id}
        if task is None:
            task=self._tasks.get(payload.get("task_id"))
            if not task or task.owner_id!=owner_id:raise ValueError("task not found for owner")
        else:
            _matching_task(task, owner_id, payload.get("task_id"))
        # Creation-time snapshot: the occurrence keeps the task's routing from
        # this moment on. A retry or resume reuses this row and never
        # recomputes the route from a possibly edited task.
        if "model_routing" not in payload:
            payload["model_routing"]=_copy(getattr(task,"model_routing",{}) or {})
        _validate_occurrence_input(payload);key=(payload["task_id"],payload["occurrence_key"])
        if key in self._occurrences:
            existing=self._occurrences[key]
            occurrence_trace(
                "occurrence_persist_result", outcome="already_exists",
                status=existing.status, attempt=existing.attempt,
            )
            return _copy(existing)
        r=OccurrenceRecord(self._next_occurrence_id,payload["task_id"],owner_id,payload["occurrence_key"].strip(),payload["definition_version"],_copy(payload["action_snapshot"]),payload["scheduled_for"],payload.get("attempt",1),payload.get("status","claimed"),payload.get("claimed_at"),payload.get("started_at"),payload.get("finished_at"),payload.get("retry_at"),_copy(payload.get("error_metadata",{})),_copy(payload.get("result_metadata",{})),preparation_metadata=_copy(payload.get("preparation_metadata",{})),model_routing=_copy(payload.get("model_routing",{})));self._occurrences[key]=r;self._next_occurrence_id+=1
        occurrence_trace(
            "occurrence_persist_result", outcome="created",
            status=r.status, attempt=r.attempt,
        )
        return _copy(r)
    async def get_occurrence(self, owner_id, task_id, occurrence_key):
        r=self._occurrences.get((task_id,occurrence_key));return _copy(r) if r and r.owner_id==owner_id else None
    async def list_occurrences(self, owner_id, task_id=None, limit=100): return [_copy(r) for r in list(self._occurrences.values()) if r.owner_id==owner_id and (task_id is None or r.task_id==task_id)][:max(0,limit)]
    async def list_recoverable_occurrences(self, owner_id, limit=100): return [_copy(r) for r in self._occurrences.values() if r.owner_id==owner_id and r.status in {"claimed","running","interrupted"}][:max(0,limit)]
    async def list_due_retry_occurrences(self, owner_id, now, limit=10):
        ref=_parse_dt(now); return sorted([_copy(r) for r in self._occurrences.values() if r.owner_id==owner_id and r.status=="retry_pending" and r.retry_at is not None and r.retry_at<=ref], key=lambda r:(r.retry_at,r.id))[:max(0,limit)]
    async def retry_hint_state(self, owner_id):
        pending=[r.retry_at for r in self._occurrences.values() if r.owner_id==owner_id and r.status=="retry_pending" and r.retry_at is not None]
        return (min(pending) if pending else None), True
    async def list_waiting_answer_occurrences(self, owner_id, limit=10):
        """The owner's occurrences parked on an open question (order-stable)."""
        return sorted([_copy(r) for r in self._occurrences.values() if r.owner_id==owner_id and r.status==WAITING_ANSWER_STATUS], key=lambda r:(r.updated_at,r.id))[:max(0,limit)]
    async def resume_waiting_for_answer(self, owner_id, task_id, occurrence_key, *, answer, answer_metadata):
        """The ONE resume edge for a parked question: park → retry_pending(now).

        ONE in-memory dict write carries the whole consume atomically with
        respect to the event loop: the answer metadata, the succeeded question
        run record, and the eligibility instant. A second correlated reply
        finds the occurrence already ``retry_pending``/``running`` and is
        refused by the transition rule (ValueError) — the downstream actions
        can never be executed twice by a duplicate answer.
        """
        r=self._occurrences.get((task_id,occurrence_key))
        if not r or r.owner_id!=owner_id or r.status!=WAITING_ANSWER_STATUS:
            return None
        now=_now()
        r.result_metadata=_copy(answer_metadata)
        r.error_metadata={}
        r.status="retry_pending"; r.retry_at=now; r.updated_at=now
        r.finished_at=None
        return _copy(r)
    async def claim_occurrence(self, owner_id, task_id, occurrence_key, *, occurrence=None):
        r=self._occurrences.get((task_id,occurrence_key))
        if occurrence is not None:
            _matching_occurrence(occurrence, owner_id, task_id, occurrence_key)
        if not r or r.owner_id!=owner_id or r.status not in {"claimed","retry_pending","interrupted"}:return None
        # The caller's snapshot is the CAS precondition: if another writer
        # moved the row since it was read, the claim loses exactly as the
        # durable ``.eq("status", current.status)`` write would.
        if occurrence is not None and r.status!=occurrence.status:return None
        r.status="running";r.claimed_at=r.claimed_at or _now();r.started_at=_now();r.updated_at=_now();return _copy(r)
    async def transition_occurrence(self, owner_id, task_id, occurrence_key, status, *, current=None, **updates):
        r=self._occurrences.get((task_id,occurrence_key))
        if current is not None:
            _matching_occurrence(current, owner_id, task_id, occurrence_key)
        if not r or r.owner_id!=owner_id:return None
        if current is not None and r.status!=current.status:return None
        if status not in OCCURRENCE_STATUSES or status not in _ALLOWED_OCCURRENCE_TRANSITIONS[r.status]:raise ValueError("invalid occurrence status transition")
        candidate={**r.as_dict(),**updates,"status":status};_validate_occurrence_input(candidate)
        for k,v in updates.items():
            if k in {"action_snapshot","occurrence_key","task_id","owner_id","definition_version","scheduled_for","model_routing"}:raise ValueError("immutable occurrence field")
            setattr(r,k,_copy(v))
        r.status=status;r.updated_at=_now()
        if status in _TERMINAL_OCCURRENCE_STATUSES:r.finished_at=r.finished_at or r.updated_at
        return _copy(r)
    def _task_steps(self, owner_id, task_id):
        """The owner's steps of ONE todo, in position order (never renumbered)."""
        return sorted((r for r in self._steps.values() if r.owner_id==owner_id and r.task_id==task_id), key=lambda r:(r.position,r.id))
    async def create_steps(self, owner_id, task_id, titles):
        """Append steps to ONE todo in the order given — all of them or none.

        Every row is validated BEFORE the store is touched, so a rejected
        title leaves no step behind (the durable path gets the same guarantee
        from ONE multi-row INSERT statement). Positions continue from the
        current maximum; they are never reused and never renumbered.
        """
        titles=list(titles)
        task=self._tasks.get(int(task_id))
        if not task or task.owner_id!=owner_id:raise ValueError("task not found for owner")
        position=max([r.position for r in self._task_steps(owner_id,int(task_id))] or [0])
        if position+len(titles)>MAX_STEPS_PER_TODO:raise ValueError(f"a todo holds at most {MAX_STEPS_PER_TODO} steps")
        prepared=[]
        for index,title in enumerate(titles):
            payload={"owner_id":owner_id,"task_id":int(task_id),"position":position+index+1,"title":title,"status":"active","version":1}
            _validate_step_input(payload); prepared.append(payload)
        stored=[]
        for payload in prepared:
            r=TodoStepRecord(self._next_step_id,payload["task_id"],owner_id,payload["position"],str(payload["title"]).strip())
            self._steps[r.id]=r; self._next_step_id+=1; stored.append(_copy(r))
        return stored
    async def list_steps(self, owner_id, task_id):
        return [_copy(r) for r in self._task_steps(owner_id,int(task_id))]
    async def get_step(self, owner_id, step_id):
        r=self._steps.get(step_id); return _copy(r) if r and r.owner_id==owner_id else None
    async def update_step(self, owner_id, step_id, expected_version, updates):
        """CAS-guarded step edit; the status/completed_at pair always agrees."""
        r=self._steps.get(step_id)
        if not r or r.owner_id!=owner_id or r.version!=expected_version:return None
        for key in ("id","task_id","owner_id","position","created_at"):
            if key in updates:raise ValueError("immutable step field")
        target=str(updates.get("status",r.status))
        if target not in STEP_STATUSES:raise ValueError("invalid step status")
        merged={**r.as_dict(),**updates,"status":target};_validate_step_input(merged)
        r.title=str(merged["title"]).strip();r.status=target;r.completed_at=(r.completed_at or _now()) if target=="completed" else None
        r.version+=1;r.updated_at=_now()
        return _copy(r)
    async def delete_step(self, owner_id, step_id, expected_version):
        """Remove ONE step under CAS. Returns True only on a real removal."""
        r=self._steps.get(step_id)
        if not r or r.owner_id!=owner_id or r.version!=expected_version:return False
        del self._steps[step_id];return True

class SupabaseTaskRepository(TaskRepository):
    supports_durable_history = True
    def __init__(self, client, fallback=None, timeout=DB_TIMEOUT):
        self._client=client;self._fallback=fallback or InMemoryTaskRepository();self._timeout=timeout;self._fallback_active=False;self._fallback_reason=""
        # Bounded local-resource cooldown (monotonic deadline; 0.0 = inactive)
        # and "this continuous degradation episode was already reported".
        self._local_resource_until=0.0;self._degraded_announced=False;self._audit_drop_announced=False
        # When the last durable operation actually succeeded (monotonic; None =
        # never in this process). A failure seconds after a success is evidence
        # of a transient transport blip, not of an unreachable store.
        self._last_ok_monotonic=None
        # Highest durable task id this process has observed. PostgreSQL's
        # bigserial sequence stays the ONLY allocator of durable ids; this is
        # never written to the database — it is only a floor handed to the
        # degraded in-memory store so a memory task can never reuse a durable
        # id (nor restart its numbering at 1 while durable tasks exist).
        self._max_durable_task_id=0
        # Owner-scoped negative event-task cache: monotonic deadline per owner
        # and a generation counter that cancels an in-flight empty fill.
        self._event_empty_until={}
        self._event_cache_generation=0
        # Owner-scoped positive next-run hint cache: deadline + parsed hint per
        # owner, with per-owner invalidation generations.
        self._next_run_hint_cache={}
        self._next_run_hint_generation={}
        self._next_run_hint_generation_seq=0
        # Owner-scoped retry-hint cache and waiting-answer negative cache.
        # Each has its own per-owner generation token for stale-fill safety.
        self._retry_hint_cache={}
        self._waiting_answer_empty_until={}
        self._retry_hint_generation={}
        self._retry_hint_generation_seq=0
        self._waiting_answer_generation={}
        self._waiting_answer_generation_seq=0
    @property
    def fallback_active(self) -> bool:
        """True when the most recent Supabase operation degraded to memory.

        Diagnostic-only: a read or write that fell back to the in-memory
        repository is NOT durable and must not be presented as such. The
        flag is cleared again after the next successful Supabase operation.
        """
        return self._fallback_active
    @property
    def fallback_reason(self) -> str:
        """Why the last operation degraded ("" while healthy).

        ``FALLBACK_REASON_UNAVAILABLE`` is set only when the failure is
        evidence the durable store could not be reached;
        ``FALLBACK_REASON_LOCAL_RESOURCE`` marks a local OS resource error,
        which must never be rendered as "Supabase unavailable".
        """
        return self._fallback_reason
    def _mark_supabase_ok(self) -> None:
        """Durable success: clear the degraded state AND any local cooldown.

        Recovery is immediate — a single successful durable operation proves the
        resource condition has cleared, so the next read/write goes to Supabase
        again with no residual backoff.
        """
        self._fallback_active = False
        self._fallback_reason = ""
        self._local_resource_until = 0.0
        self._degraded_announced = False
        self._audit_drop_announced = False
        self._last_ok_monotonic = time.monotonic()
    def _in_local_resource_cooldown(self) -> bool:
        """True while the bounded post-local-failure window is still open."""
        return time.monotonic() < self._local_resource_until
    def _event_tasks_negatively_cached(self, owner_id: int) -> bool:
        """True only for a healthy, unexpired negative entry for THIS owner."""
        if self._fallback_active or self._in_local_resource_cooldown():
            return False
        deadline = self._event_empty_until.get(int(owner_id))
        return deadline is not None and time.monotonic() < deadline
    def _invalidate_event_tasks(self, owner_id: int) -> None:
        """Drop the negative entry and disqualify any in-flight empty fill."""
        self._event_cache_generation += 1
        self._event_empty_until.pop(int(owner_id), None)
    def _remember_empty_event_tasks(self, owner_id: int, generation: int) -> None:
        """Store a durable empty answer only if no mutation intervened."""
        if generation != self._event_cache_generation:
            return
        now = time.monotonic()
        if len(self._event_empty_until) >= _EVENT_EMPTY_CACHE_MAX_OWNERS:
            for key in [k for k, deadline in self._event_empty_until.items() if deadline <= now]:
                self._event_empty_until.pop(key, None)
            while len(self._event_empty_until) >= _EVENT_EMPTY_CACHE_MAX_OWNERS:
                self._event_empty_until.pop(next(iter(self._event_empty_until)), None)
        self._event_empty_until[int(owner_id)] = now + _EVENT_EMPTY_CACHE_TTL_SECONDS
    def _next_run_hint_cached(self, owner_id: int):
        """Return ``(hit, hint)`` for a healthy, unexpired owner entry."""
        if self._fallback_active or self._in_local_resource_cooldown():
            return False, None
        owner_id = int(owner_id)
        entry = self._next_run_hint_cache.get(owner_id)
        if entry is None:
            return False, None
        deadline, hint = entry
        if time.monotonic() >= deadline:
            self._next_run_hint_cache.pop(owner_id, None)
            return False, None
        return True, hint
    def _invalidate_next_run_hint(self, owner_id: int) -> None:
        """Drop this owner's hint and disqualify its in-flight hint read."""
        owner_id = int(owner_id)
        self._next_run_hint_cache.pop(owner_id, None)
        self._next_run_hint_generation.pop(owner_id, None)
        self._next_run_hint_generation_seq += 1
        self._next_run_hint_generation[owner_id] = self._next_run_hint_generation_seq
        while len(self._next_run_hint_generation) > _NEXT_RUN_HINT_CACHE_MAX_OWNERS:
            oldest = next(iter(self._next_run_hint_generation))
            if oldest == owner_id:
                break
            self._next_run_hint_generation.pop(oldest, None)
    def _remember_next_run_hint(self, owner_id: int, generation: int, hint) -> None:
        """Store a successful durable hint only if no mutation intervened."""
        owner_id = int(owner_id)
        if generation != self._next_run_hint_generation.get(owner_id, 0):
            return
        if self._fallback_active or self._in_local_resource_cooldown():
            return
        now = time.monotonic()
        if owner_id not in self._next_run_hint_cache and len(self._next_run_hint_cache) >= _NEXT_RUN_HINT_CACHE_MAX_OWNERS:
            for key in [k for k, (deadline, _hint) in self._next_run_hint_cache.items() if deadline <= now]:
                self._next_run_hint_cache.pop(key, None)
            while len(self._next_run_hint_cache) >= _NEXT_RUN_HINT_CACHE_MAX_OWNERS:
                self._next_run_hint_cache.pop(next(iter(self._next_run_hint_cache)), None)
        self._next_run_hint_cache[owner_id] = (now + _NEXT_RUN_HINT_CACHE_TTL_SECONDS, hint)
    def _bump_owner_generation(self, generations, seq: int, owner_id: int) -> int:
        owner_id=int(owner_id)
        seq+=1
        generations[owner_id]=seq
        while len(generations)>_NEXT_RUN_HINT_CACHE_MAX_OWNERS:
            oldest=next(iter(generations))
            if oldest==owner_id: break
            generations.pop(oldest,None)
        return seq
    @staticmethod
    def _retry_membership_changed(old_status, new_status, old_retry_at, new_retry_at) -> bool:
        was_retry=old_status=="retry_pending"
        is_retry=new_status=="retry_pending"
        if was_retry!=is_retry: return True
        return was_retry and _parse_dt(old_retry_at)!=_parse_dt(new_retry_at)
    @staticmethod
    def _waiting_answer_membership_changed(old_status, new_status) -> bool:
        return (old_status==WAITING_ANSWER_STATUS)!=(new_status==WAITING_ANSWER_STATUS)
    def _invalidate_for_occurrence_change(self, owner_id: int, old_status, new_status, *, old_retry_at=None, new_retry_at=None) -> None:
        if self._retry_membership_changed(old_status,new_status,old_retry_at,new_retry_at):
            self._invalidate_retry_hint(owner_id)
        if self._waiting_answer_membership_changed(old_status,new_status):
            self._invalidate_waiting_answer_empty(owner_id)
    def _invalidate_retry_hint(self, owner_id: int) -> None:
        owner_id=int(owner_id)
        self._retry_hint_cache.pop(owner_id,None)
        self._retry_hint_generation_seq=self._bump_owner_generation(self._retry_hint_generation,self._retry_hint_generation_seq,owner_id)
    def _invalidate_waiting_answer_empty(self, owner_id: int) -> None:
        owner_id=int(owner_id)
        self._waiting_answer_empty_until.pop(owner_id,None)
        self._waiting_answer_generation_seq=self._bump_owner_generation(self._waiting_answer_generation,self._waiting_answer_generation_seq,owner_id)
    def _retry_hint_cached(self, owner_id: int):
        if self._fallback_active or self._in_local_resource_cooldown():
            return False,None
        owner_id=int(owner_id)
        entry=self._retry_hint_cache.get(owner_id)
        if entry is None: return False,None
        deadline,hint=entry
        if time.monotonic()>=deadline:
            self._retry_hint_cache.pop(owner_id,None)
            return False,None
        return True,hint
    def _remember_retry_hint(self, owner_id: int, generation: int, hint) -> None:
        owner_id=int(owner_id)
        if generation!=self._retry_hint_generation.get(owner_id,0): return
        if self._fallback_active or self._in_local_resource_cooldown(): return
        now=time.monotonic()
        if owner_id not in self._retry_hint_cache and len(self._retry_hint_cache)>=_RETRY_HINT_CACHE_MAX_OWNERS:
            for key in [k for k,(deadline,_hint) in self._retry_hint_cache.items() if deadline<=now]:
                self._retry_hint_cache.pop(key,None)
            while len(self._retry_hint_cache)>=_RETRY_HINT_CACHE_MAX_OWNERS:
                self._retry_hint_cache.pop(next(iter(self._retry_hint_cache)),None)
        self._retry_hint_cache[owner_id]=(now+_RETRY_HINT_CACHE_TTL_SECONDS,hint)
    def _waiting_answer_negatively_cached(self, owner_id: int) -> bool:
        if self._fallback_active or self._in_local_resource_cooldown(): return False
        deadline=self._waiting_answer_empty_until.get(int(owner_id))
        return deadline is not None and time.monotonic()<deadline
    def _remember_empty_waiting_answers(self, owner_id: int, generation: int) -> None:
        owner_id=int(owner_id)
        if generation!=self._waiting_answer_generation.get(owner_id,0): return
        if self._fallback_active or self._in_local_resource_cooldown(): return
        now=time.monotonic()
        if owner_id not in self._waiting_answer_empty_until and len(self._waiting_answer_empty_until)>=_WAITING_ANSWER_EMPTY_MAX_OWNERS:
            for key in [k for k,deadline in self._waiting_answer_empty_until.items() if deadline<=now]:
                self._waiting_answer_empty_until.pop(key,None)
            while len(self._waiting_answer_empty_until)>=_WAITING_ANSWER_EMPTY_MAX_OWNERS:
                self._waiting_answer_empty_until.pop(next(iter(self._waiting_answer_empty_until)),None)
        self._waiting_answer_empty_until[owner_id]=now+_WAITING_ANSWER_EMPTY_TTL_SECONDS
    def _mark_fallback(self, exc=None) -> None:
        """Enter the degraded state with a TRUTHFUL reason.

        Every exception still degrades (resilience is unchanged); only the
        REASON is classified, so a provider-wide quota restriction is never
        reported as a store outage and a local resource error never becomes a
        "Supabase unavailable" claim while a real store failure still does.

        A local-resource failure arms the bounded cooldown. A confirmed
        project restriction needs neither: the shared breaker already
        suppresses every request, so it is reported ONCE per episode instead of
        once per incoming event. The ``TASK_FALLBACK_CLASSIFIED`` diagnostic
        stays local-resource specific; the per-operation warning at each call
        site is deduplicated the same way by ``_degrade``.
        """
        reason = _classify_degradation(exc)
        self._fallback_active = True
        self._fallback_reason = reason
        if reason == FALLBACK_REASON_UNAVAILABLE:
            # A store-level failure is not a local-resource episode: never let a
            # stale cooldown hide it, and never suppress its reporting.
            self._local_resource_until = 0.0
            self._degraded_announced = False
            return
        if getattr(exc, "reason", None) == FALLBACK_REASON_LOCAL_RESOURCE:
            # A cooldown-SKIPPED call must not extend the window: otherwise a
            # continuous stream of events would keep pushing the deadline
            # forward and the durable path would never be retried.
            return
        if reason == FALLBACK_REASON_RESTRICTED:
            # A project-wide restriction supersedes the short local-resource
            # window, and the breaker already suppresses every request.
            self._local_resource_until = 0.0
            self._degraded_announced = True
            return
        self._local_resource_until = time.monotonic() + _LOCAL_RESOURCE_COOLDOWN_SECONDS
        if self._degraded_announced:
            return
        self._degraded_announced = True
        # Structured diagnostic: the per-operation warning logs the exception
        # string, which is the OS text for the local errno and by itself cannot
        # distinguish a local resource shortage from a store outage (that is
        # the exact gap that made the live misclassification possible).
        # Production's separate ``ConnectionTerminated`` line is now reported as
        # a gap rather than correlated by hand, so the next episode says whether
        # the errno-11 read failure followed a peer/HTTP-2 teardown or happened
        # with no teardown observed at all in this process.
        # ``phase``, ``elapsed``, ``since_ok`` and ``since_teardown`` are the
        # deciders:
        #   * elapsed ~= the transport deadline (8s) -> the deadline expired;
        #   * elapsed ~= 0s -> the socket refused the read immediately;
        #   * phase -> read vs write vs connect vs protocol termination;
        #   * since_ok -> the durable path was healthy moments before;
        #   * since_teardown -> a peer/HTTP-2 termination just happened (or not).
        # All five are numbers/enums only (no message, URL, header or token).
        from backend.db.client import db_inflight_seconds, seconds_since_transport_teardown

        since_ok = (
            "never" if self._last_ok_monotonic is None
            else _format_evidence_seconds(time.monotonic() - self._last_ok_monotonic)
        )
        teardown_ago = seconds_since_transport_teardown()
        logger.warning(
            "TASK_FALLBACK_CLASSIFIED reason=%s phase=%s exception=%s chain=%s "
            "elapsed=%s since_ok=%s since_teardown=%s message=%s",
            self._fallback_reason, _transport_phase(exc), type(exc).__name__,
            _describe_exception_chain(exc),
            _format_evidence_seconds(db_inflight_seconds(exc)),
            since_ok,
            "none" if teardown_ago is None else _format_evidence_seconds(teardown_ago),
            str(exc)[:200],
        )
    def _degrade(self, message: str, exc: Exception, *, align_ids: bool = False) -> None:
        """Enter the degraded state and report it — at most once per episode.

        ``message`` keeps the call site's own wording and carries exactly one
        ``%s`` for the exception. A sustained local-resource or restriction
        episode must not emit a fresh warning pair for every caller (every
        incoming Telegram event), so only the FIRST failure of such an episode
        is logged; a genuine store failure, and the first failure after
        recovery, are always logged.
        """
        reason = _classify_degradation(exc)
        announce = (reason == FALLBACK_REASON_UNAVAILABLE) or (not self._degraded_announced)
        if align_ids:
            self._degrade_to_fallback(exc)
        else:
            self._mark_fallback(exc)
        if announce:
            logger.warning(message, exc)
    def _trace_fallback(
        self, operation: str, outcome: str, *, exc: BaseException | None = None,
        result: str = "", count: int | None = None,
    ) -> None:
        """Trace one occurrence-visible fallback without changing its behavior.

        The event is emitted only when an occurrence scope is active; ordinary
        task traffic stays silent. It carries no owner/peer/message ids or raw
        exception text.
        """
        fields: dict[str, Any] = {
            "operation": operation,
            "outcome": outcome,
            "category": "memory_fallback",
            "fallback_backend": type(self._fallback).__name__,
        }
        if exc is not None:
            fields["exception"] = type(exc).__name__
        if result:
            fields["result"] = result
        if count is not None:
            fields["count"] = count
        occurrence_trace("repository_fallback", **fields)

    async def _fallback_for(self, operation: str, call, *, result_kind: str = "record"):
        """Run the existing fallback and report its outcome, never replacing it."""
        try:
            result = await call()
        except asyncio.CancelledError:
            self._trace_fallback(operation, "fallback_cancelled")
            raise
        except Exception as exc:
            self._trace_fallback(operation, "fallback_failed", exc=exc)
            raise
        if result_kind == "rows":
            self._trace_fallback(
                operation, "memory_fallback", result="rows",
                count=len(result or []),
            )
        elif result_kind == "hit_miss":
            self._trace_fallback(
                operation, "memory_fallback",
                result="hit" if result is not None else "miss",
            )
        else:
            self._trace_fallback(
                operation, "memory_fallback",
                result="present" if result is not None else "missing",
            )
        return result

    def _history_unavailable(self, message: str, exc: Exception):
        """Log once per episode, keep the degraded diagnostic, and fail closed.

        Unlike the generic task path this never calls ``self._fallback``:
        History state is durable-only, so process memory is not a substitute.
        """
        local = _classify_degradation(exc) == FALLBACK_REASON_LOCAL_RESOURCE
        announce = (not local) or (not self._degraded_announced)
        self._mark_fallback(exc)
        if announce:
            logger.warning(message, exc)
        raise HistoryStorageUnavailable(HISTORY_UNAVAILABLE_MESSAGE) from exc

    def _annotate_fallback(self, record):
        if record is not None:
            record.fallback_backend = type(self._fallback).__name__
            record.fallback_reason = self._fallback_reason
        return record
    def _annotate_deletion(self, result):
        result.fallback_backend = type(self._fallback).__name__
        result.fallback_reason = self._fallback_reason
        return result
    def _observe_durable_task(self, record) -> None:
        task_id = record.get("id") if isinstance(record, dict) else getattr(record, "id", None)
        if isinstance(task_id, int) and task_id > self._max_durable_task_id:
            self._max_durable_task_id = task_id
    def _degrade_to_fallback(self, exc=None) -> None:
        """Enter the degraded state and align the fallback's provisional ids."""
        self._mark_fallback(exc)
        advance = getattr(self._fallback, "never_issue_ids_below", None)
        if callable(advance):
            advance(self._max_durable_task_id)
    async def _observe_durable_ceiling(self, owner_id: int) -> None:
        """Best-effort durable id ceiling before degrading to memory.

        A failed write does not prove the reads are down: learn the highest
        durable id first so the fallback cannot restart its numbering at 1
        while durable tasks exist. Any failure here is irrelevant — the
        fallback is already non-durable.
        """
        try:
            result = await self._run_checked(lambda: self._client.table("ai_tasks").select("id").eq("owner_id", owner_id).order("id", desc=True).limit(1).execute(), timeout=min(self._timeout, 3.0))
            rows = getattr(result, "data", None) or []
            if rows:
                self._observe_durable_task(rows[0])
        except asyncio.CancelledError:
            raise
        except Exception:
            return
    async def _run(self, fn, label=""):
        # Synchronous Supabase work goes through the DB layer's single bounded
        # pool: a fresh worker per call let task persistence and the audit paths
        # together occupy an unbounded share of the loop's shared default
        # executor and hold one socket per concurrent call on the one shared
        # client.  ``label`` is the bounded call-site name so the five-minute
        # summary can attribute the request without a second client.
        from backend.db.client import run_sync_db
        if self._in_local_resource_cooldown():
            raise LocalResourceCooldown()
        try:return await run_sync_db(fn,timeout=self._timeout,egress_label=label)
        except asyncio.CancelledError:raise
    async def _run_checked(self, fn, timeout=None, label=""):
        """Like ``_run`` but propagates failures.

        ``_run`` swallows every failure (returning None); a durable delete
        must be able to tell a real row removal from a swallowed transport
        failure before it reports durability, so it uses this variant.
        """
        from backend.db.client import run_sync_db
        if self._in_local_resource_cooldown():
            raise LocalResourceCooldown()
        return await run_sync_db(
            fn, timeout=timeout or self._timeout, egress_label=label
        )
    def _task_payload(self, owner_id, data):
        payload={**data,"owner_id":owner_id};_validate_task_input(payload, require_event_scope=True)
        if not payload.get("model_routing"): payload.pop("model_routing", None)
        payload.pop("event_chat_id", None)
        return {k:_serialize(v) for k,v in payload.items() if k not in {"id","created_at","updated_at","terminal_at","version"}}
    def _occurrence_payload(self, owner_id, data):
        payload={**data,"owner_id":owner_id};_validate_occurrence_input(payload);return {k:_serialize(v) for k,v in payload.items() if k not in {"id","created_at","updated_at"}}
    async def create_task(self, owner_id, data):
        payload=self._task_payload(owner_id,data)
        logger.info("TASK_PERSIST_CREATE_ATTEMPT repository=%s owner_id=%s", type(self).__name__, owner_id)
        try:
            result=await self._run(lambda:self._client.table("ai_tasks").insert(payload).execute());row=getattr(result,"data",None)
            if not row:raise RuntimeError("Supabase task insert returned no row")
            self._mark_supabase_ok()
            record = _task_from_row(row[0] if isinstance(row,list) else row)
            self._observe_durable_task(record)
            self._invalidate_event_tasks(owner_id)
            self._invalidate_next_run_hint(owner_id)
            logger.info("TASK_PERSIST_CREATE_SUCCESS repository=%s task_id=%s", type(self).__name__, record.id)
            return record
        except (ValueError,TypeError):raise
        except Exception as exc:
            if _missing_model_routing_column(exc):
                raise ValueError(
                    "the ai_tasks.model_routing column is missing; apply "
                    "supabase/migrations/20261209000000_add_task_model_routing.sql"
                ) from exc
            await self._observe_durable_ceiling(owner_id)
            self._degrade(
                f"TASK_PERSIST_FALLBACK repository={type(self).__name__} "
                "operation=create_task exception=%s",
                exc, align_ids=True,
            )
            logger.warning("AI_TASK_TRACE stage=create_task_fallback_start backend=InMemoryTaskRepository reason=%s detail=%s", type(exc).__name__, str(exc)[:160])
            try:
                record = await self._fallback.create_task(owner_id,data)
            except asyncio.CancelledError:
                raise
            except Exception as fallback_exc:
                logger.warning("AI_TASK_TRACE stage=create_task_fallback_result success=false exception=%s detail=%s", type(fallback_exc).__name__, str(fallback_exc)[:160])
                raise
            logger.info("AI_TASK_TRACE stage=create_task_fallback_result success=true task_id=%s version=%s backend=InMemoryTaskRepository", record.id, record.version)
            # Observability annotation (not a schema field): lets the caller's
            # terminal trace report the true final backend and fallback usage.
            record.fallback_backend = type(self._fallback).__name__
            record.fallback_reason = self._fallback_reason
            self._invalidate_event_tasks(owner_id)
            self._invalidate_next_run_hint(owner_id)
            return record
    async def get_task(self, owner_id, task_id):
        try:
            result=await self._run(lambda:self._client.table("ai_tasks").select("*").eq("id",task_id).eq("owner_id",owner_id).limit(1).execute())
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._degrade("Supabase task read failed; using fallback: %s",exc)
            return await self._fallback_for(
                "get_task", lambda: self._fallback.get_task(owner_id,task_id),
                result_kind="hit_miss",
            )
        # Transport succeeded. Mapping/validation failures from here are DATA
        # failures and must never be reported as an outage or swapped for an
        # empty in-memory answer.
        self._mark_supabase_ok()
        record=_map_record(getattr(result,"data",None),_task_from_row,"get_task")
        if record is not None:self._observe_durable_task(record)
        return record
    async def list_tasks(self, owner_id):
        try:
            result=await self._run(lambda:self._client.table("ai_tasks").select("*").eq("owner_id",owner_id).order("updated_at",desc=True).execute())
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._degrade("Supabase task list failed; using fallback: %s",exc)
            return await self._fallback.list_tasks(owner_id)
        self._mark_supabase_ok()
        records=_map_rows(getattr(result,"data",None),_task_from_row,"list_tasks")
        for record in records:self._observe_durable_task(record)
        return records
    async def list_due_tasks(self, owner_id, now, limit=10):
        try:
            result=await self._run(lambda:self._client.table("ai_tasks").select("*").eq("owner_id",owner_id).eq("status","active").lte("next_run_at",_serialize(now)).order("next_run_at").order("id").limit(limit).execute(),label="scheduler_wake")
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._degrade("Supabase due task query failed; using fallback: %s",exc)
            return await self._fallback.list_due_tasks(owner_id,now,limit)
        self._mark_supabase_ok()
        return _map_rows(getattr(result,"data",None),_task_from_row,"list_due_tasks")
    async def next_run_hint_state(self, owner_id):
        """Earliest boundary plus whether the read was trustworthy.

        An empty result is a REAL answer (no active scheduled task exists);
        a failed read is reported as unknown so the scheduler still runs the
        due-task query instead of hiding work behind a transient error.
        Successful healthy durable answers are cached per owner for a bounded
        window so consecutive scheduler wakes do not repeat the same read.
        """
        owner_id=int(owner_id)
        cached, hint = self._next_run_hint_cached(owner_id)
        if cached:
            return hint,True
        generation=self._next_run_hint_generation.get(owner_id,0)
        try:
            result=await self._run(lambda:self._client.table("ai_tasks").select("next_run_at").eq("owner_id",owner_id).eq("status","active").order("next_run_at").limit(1).execute(),label="scheduler_wake")
        except asyncio.CancelledError:raise
        except Exception:return None,False
        rows=getattr(result,"data",None) or []
        if not rows:
            self._remember_next_run_hint(owner_id,generation,None)
            return None,True
        raw=rows[0].get("next_run_at")
        hint=_parse_dt(raw)
        if hint is not None or raw is None:
            self._remember_next_run_hint(owner_id,generation,hint)
        return hint,True
    async def next_run_hint(self, owner_id):
        """Earliest active boundary (advisory). Never degrades the store.

        A boundary already due is returned too — the hint must never hide a
        due task.
        """
        hint,_known=await self.next_run_hint_state(owner_id)
        return hint
    async def retry_hint_state(self, owner_id):
        """Earliest retry_pending instant plus whether the read is trustworthy.

        Successful healthy durable answers are cached per owner for a bounded
        window so idle scheduler wakes skip the due-retry query entirely. A
        failed/ambiguous read is unknown and never hides a due retry.
        """
        owner_id=int(owner_id)
        cached,hint=self._retry_hint_cached(owner_id)
        if cached: return hint,True
        generation=self._retry_hint_generation.get(owner_id,0)
        try:
            result=await self._run(lambda:self._client.table("ai_task_occurrences").select("retry_at").eq("owner_id",owner_id).eq("status","retry_pending").order("retry_at").limit(1).execute(),label="scheduler_wake")
        except asyncio.CancelledError:raise
        except Exception:return None,False
        rows=getattr(result,"data",None) or []
        if not rows:
            self._remember_retry_hint(owner_id,generation,None)
            return None,True
        raw=rows[0].get("retry_at")
        hint=_parse_dt(raw)
        if hint is None and raw is not None:
            return None,False
        self._remember_retry_hint(owner_id,generation,hint)
        return hint,True
    async def discard_unstarted_occurrences(self, owner_id, task_id, reference):
        """Delete the task's future, never-started occurrences (edit path)."""
        try:
            result=await self._run_checked(lambda:self._client.table("ai_task_occurrences").delete().eq("owner_id",owner_id).eq("task_id",task_id).eq("status","claimed").gt("scheduled_for",_serialize(reference)).execute())
            self._mark_supabase_ok()
            rows=getattr(result,"data",None)
            return len(rows) if isinstance(rows,list) else 0
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._degrade("Supabase unstarted occurrence discard failed; using fallback: %s",exc)
            return await self._fallback.discard_unstarted_occurrences(owner_id,task_id,reference)
    async def list_event_tasks(self, owner_id, limit=10):
        owner_id=int(owner_id)
        if self._event_tasks_negatively_cached(owner_id):
            return []
        generation=self._event_cache_generation
        try:
            result=await self._run(lambda:self._client.table("ai_tasks").select("*").eq("owner_id",owner_id).eq("status","active").eq("schedule_type","event").order("id").limit(limit).execute(),label="task_event_query")
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._degrade("Supabase event task query failed; using fallback: %s",exc)
            return await self._fallback.list_event_tasks(owner_id,limit)
        self._mark_supabase_ok()
        tasks=_map_rows(getattr(result,"data",None),_task_from_row,"list_event_tasks")
        if tasks:
            self._event_empty_until.pop(owner_id,None)
        else:
            self._remember_empty_event_tasks(owner_id,generation)
        return tasks
    async def update_task(self, owner_id, task_id, expected_version, updates):
        current=await self.get_task(owner_id,task_id)
        if current is None or current.version!=expected_version:return None
        if "status" in updates and not _task_status_transition_allowed(current,updates["status"]):raise ValueError("invalid task status transition")
        merged=current.as_dict();merged.update(updates);merged["owner_id"]=owner_id;_guard_event_scope_update(current, updates, merged);_validate_task_input(merged);outgoing={k:_serialize(v) for k,v in updates.items() if k not in {"id","created_at","updated_at","terminal_at","version"}};outgoing["version"]=expected_version+1
        if "model_routing" in updates: outgoing["model_routing"]=dict(merged.get("model_routing") or {})
        if updates.get("status") in _TERMINAL_TASK_STATUSES and current.terminal_at is None:outgoing["terminal_at"]=_now().isoformat()
        try:
            result=await self._run(lambda:self._client.table("ai_tasks").update(outgoing).eq("id",task_id).eq("owner_id",owner_id).eq("version",expected_version).execute());row=getattr(result,"data",None);self._mark_supabase_ok();updated=_task_from_row(row[0] if isinstance(row,list) else row) if row else None
            if updated is not None:
                self._invalidate_event_tasks(owner_id)
                self._invalidate_next_run_hint(owner_id)
            return updated
        except (ValueError,TypeError):raise
        except Exception as exc:
            if _missing_model_routing_column(exc):
                raise ValueError(
                    "the ai_tasks.model_routing column is missing; apply "
                    "supabase/migrations/20261209000000_add_task_model_routing.sql"
                ) from exc
            self._degrade("Supabase task update failed; using fallback: %s",exc)
            updated=await self._fallback_for(
                "update_task",
                lambda: self._fallback.update_task(owner_id,task_id,expected_version,updates),
            )
            if updated is not None:
                self._invalidate_event_tasks(owner_id)
                self._invalidate_next_run_hint(owner_id)
            return self._annotate_fallback(updated)
    async def advance_next_run(self, owner_id, task_id, expected_version, next_run_at):
        """Advance ONLY the boundary: ONE CAS write, no pre-read.

        ``update_task`` reads the row first in order to merge and validate the
        whole definition and to check a status transition. An advance changes
        exactly one column, so the version predicate is the only authority it
        needs: a stale writer matches no row and gets ``None``, precisely like
        ``update_task``, and the same ``version + 1`` bump is written. The
        ``schedule_type <> 'todo'`` predicate keeps the "a todo has no next
        run" invariant that merged-row validation used to enforce, and
        ``next_run_at`` itself is validated here because it is the only value
        being written.
        """
        if next_run_at is not None and not isinstance(next_run_at, datetime):
            raise ValueError("next_run_at must be a datetime or None")
        outgoing={"next_run_at":_serialize(next_run_at),"version":expected_version+1}
        try:
            result=await self._run(lambda:self._client.table("ai_tasks").update(outgoing).eq("id",task_id).eq("owner_id",owner_id).eq("version",expected_version).neq("schedule_type","todo").execute());row=getattr(result,"data",None);self._mark_supabase_ok();updated=_task_from_row(row[0] if isinstance(row,list) else row) if row else None
            if updated is not None:self._invalidate_next_run_hint(owner_id)
            return updated
        except (ValueError,TypeError):raise
        except Exception as exc:
            self._degrade("Supabase task advance failed; using fallback: %s",exc)
            updated=await self._fallback_for(
                "advance_next_run",
                lambda: self._fallback.advance_next_run(owner_id,task_id,expected_version,next_run_at),
            )
            if updated is not None:self._invalidate_next_run_hint(owner_id)
            return self._annotate_fallback(updated)
    async def transition_task(self, owner_id, task_id, status, expected_version=None):
        current=await self.get_task(owner_id,task_id)
        if not current:return None
        if status not in TASK_STATUSES or not _task_status_transition_allowed(current,status):raise ValueError("invalid task status transition")
        return await self.update_task(owner_id,task_id,expected_version if expected_version is not None else current.version,{"status":status})
    async def delete_task(self, owner_id, task_id, expected_version):
        """Physically DELETE the owner's task row (never a status write).

        Occurrences are deleted first: ``ai_task_occurrences.task_id`` is
        ``ON DELETE RESTRICT``, so PostgreSQL refuses to remove a task that
        still has children. The task delete is CAS-guarded on the version and
        its affected rows are what decides the reported outcome — a swallowed
        failure is never reported as a durable deletion.
        """
        try:
            result=await self._run_checked(lambda:self._client.table("ai_tasks").select("*").eq("id",task_id).eq("owner_id",owner_id).limit(1).execute())
            row=getattr(result,"data",None)
            record=_task_from_row(row[0] if isinstance(row,list) else row) if row else None
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._degrade("Supabase task delete read failed; using fallback: %s",exc,align_ids=True)
            result=await self._fallback.delete_task(owner_id,task_id,expected_version)
            if result.deleted:
                self._invalidate_event_tasks(owner_id)
                self._invalidate_next_run_hint(owner_id)
                self._invalidate_retry_hint(owner_id)
                self._invalidate_waiting_answer_empty(owner_id)
            return self._annotate_deletion(result)
        if record is None:
            self._mark_supabase_ok()
            return TaskDeletionResult(DELETION_NOT_FOUND,task_id)
        if record.version!=expected_version:
            self._mark_supabase_ok()
            return TaskDeletionResult(DELETION_STALE,task_id,task=record)
        occurrences_removed=False
        try:
            await self._run_checked(lambda:self._client.table("ai_task_occurrences").delete().eq("task_id",task_id).eq("owner_id",owner_id).execute())
            occurrences_removed=True
            deleted=await self._run_checked(lambda:self._client.table("ai_tasks").delete().eq("id",task_id).eq("owner_id",owner_id).eq("version",expected_version).execute())
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._degrade("Supabase task delete failed; using fallback: %s",exc,align_ids=True)
            result=await self._fallback.delete_task(owner_id,task_id,expected_version)
            if result.deleted:
                self._invalidate_event_tasks(owner_id)
                self._invalidate_next_run_hint(owner_id)
                self._invalidate_retry_hint(owner_id)
                self._invalidate_waiting_answer_empty(owner_id)
            elif occurrences_removed:
                self._invalidate_retry_hint(owner_id)
                self._invalidate_waiting_answer_empty(owner_id)
            return self._annotate_deletion(result)
        rows=getattr(deleted,"data",None)
        self._mark_supabase_ok()
        self._invalidate_retry_hint(owner_id)
        self._invalidate_waiting_answer_empty(owner_id)
        if rows:
            self._invalidate_event_tasks(owner_id)
            self._invalidate_next_run_hint(owner_id)
        if not rows:
            # The row changed or disappeared between the CAS read and the
            # delete: no durable row removal can be claimed.
            return TaskDeletionResult(DELETION_STALE,task_id,task=record)
        return TaskDeletionResult(DELETION_DELETED,task_id,task=record)
    async def create_occurrence(self, owner_id, data, *, task=None):
        task_id=int(data.get("task_id",0))
        if task is None:
            task=await self.get_task(owner_id,task_id)
            if not task:raise ValueError("task not found for owner")
        else:
            _matching_task(task, owner_id, task_id)
        if "model_routing" not in data:
            data={**data,"model_routing":dict(getattr(task,"model_routing",{}) or {})}
        payload=self._occurrence_payload(owner_id,data)
        try:
            logger.info("TASK_OCCURRENCE_PERSIST_CREATE_ATTEMPT repository=%s owner_id=%s task_id=%s", type(self).__name__, owner_id, payload["task_id"])
            result=await self._run(lambda:self._client.table("ai_task_occurrences").insert(payload).execute());row=getattr(result,"data",None)
            if not row:raise RuntimeError("Supabase occurrence insert returned no row")
            self._mark_supabase_ok()
            record = _occurrence_from_row(row[0] if isinstance(row,list) else row)
            self._invalidate_for_occurrence_change(owner_id,None,record.status)
            occurrence_trace(
                "occurrence_persist_result", outcome="created",
                status=record.status, attempt=record.attempt,
            )
            logger.info("TASK_OCCURRENCE_PERSIST_CREATE_SUCCESS repository=%s occurrence_id=%s", type(self).__name__, record.id)
            return record
        except (ValueError,TypeError):raise
        except asyncio.CancelledError:raise
        except Exception as exc:
            if _is_duplicate_key_error(exc):
                existing=await self.get_occurrence(owner_id,payload["task_id"],payload["occurrence_key"])
                if existing is not None:
                    occurrence_trace(
                        "occurrence_persist_result", outcome="already_exists",
                        status=existing.status, attempt=existing.attempt,
                    )
                    return existing
            self._degrade(
                f"TASK_OCCURRENCE_PERSIST_FALLBACK repository={type(self).__name__} "
                "operation=create_occurrence exception=%s",
                exc,
            )
            created=await self._fallback_for(
                "create_occurrence",
                lambda: self._fallback.create_occurrence(owner_id,data),
            )
            self._invalidate_for_occurrence_change(
                owner_id,None,getattr(created,"status",None) or payload.get("status","claimed")
            )
            return created
    async def get_occurrence(self, owner_id, task_id, occurrence_key):
        try:
            result=await self._run(lambda:self._client.table("ai_task_occurrences").select("*").eq("task_id",task_id).eq("occurrence_key",occurrence_key).eq("owner_id",owner_id).limit(1).execute())
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._degrade("Supabase occurrence read failed; using fallback: %s",exc)
            return await self._fallback_for(
                "get_occurrence",
                lambda: self._fallback.get_occurrence(owner_id,task_id,occurrence_key),
                result_kind="hit_miss",
            )
        self._mark_supabase_ok()
        return _map_record(getattr(result,"data",None),_occurrence_from_row,"get_occurrence")
    async def list_occurrences(self, owner_id, task_id=None, limit=100):
        try:
            query=self._client.table("ai_task_occurrences").select("*").eq("owner_id",owner_id)
            if task_id is not None:query=query.eq("task_id",task_id)
            result=await self._run(lambda:query.order("scheduled_for",desc=True).limit(limit).execute())
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._degrade("Supabase occurrence list failed; using fallback: %s",exc)
            return await self._fallback_for(
                "list_occurrences",
                lambda: self._fallback.list_occurrences(owner_id,task_id,limit),
                result_kind="rows",
            )
        self._mark_supabase_ok()
        return _map_rows(getattr(result,"data",None),_occurrence_from_row,"list_occurrences")
    async def list_recoverable_occurrences(self, owner_id, limit=100):
        try:
            result=await self._run(lambda:self._client.table("ai_task_occurrences").select("*").eq("owner_id",owner_id).in_("status",["claimed","running","interrupted"]).order("updated_at").limit(limit).execute(),label="scheduler_recovery")
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._degrade("Supabase recovery query failed; using fallback: %s",exc)
            return await self._fallback_for(
                "list_recoverable_occurrences",
                lambda: self._fallback.list_recoverable_occurrences(owner_id,limit),
                result_kind="rows",
            )
        self._mark_supabase_ok()
        return _map_rows(getattr(result,"data",None),_occurrence_from_row,"list_recoverable_occurrences")
    async def list_due_retry_occurrences(self, owner_id, now, limit=10):
        try:
            result=await self._run(lambda:self._client.table("ai_task_occurrences").select("*").eq("owner_id",owner_id).eq("status","retry_pending").lte("retry_at",_serialize(now)).order("retry_at").limit(limit).execute(),label="scheduler_wake")
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._degrade("Supabase retry query failed; using fallback: %s",exc)
            due=await self._fallback_for(
                "list_due_retry_occurrences",
                lambda: self._fallback.list_due_retry_occurrences(owner_id,now,limit),
                result_kind="rows",
            )
            self._invalidate_retry_hint(owner_id)
            return due
        self._mark_supabase_ok()
        self._invalidate_retry_hint(owner_id)
        return _map_rows(getattr(result,"data",None),_occurrence_from_row,"list_due_retry_occurrences")
    async def list_waiting_answer_occurrences(self, owner_id, limit=10):
        """The owner's parked questions (oldest first); degrades to the fallback."""
        owner_id=int(owner_id)
        if self._waiting_answer_negatively_cached(owner_id):
            return []
        generation=self._waiting_answer_generation.get(owner_id,0)
        try:
            result=await self._run(lambda:self._client.table("ai_task_occurrences").select("*").eq("owner_id",owner_id).eq("status",WAITING_ANSWER_STATUS).order("updated_at").limit(limit).execute())
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._degrade("Supabase pending-question query failed; using fallback: %s",exc)
            return await self._fallback_for(
                "list_waiting_answer_occurrences",
                lambda: self._fallback.list_waiting_answer_occurrences(owner_id,limit),
                result_kind="rows",
            )
        self._mark_supabase_ok()
        records=_map_rows(getattr(result,"data",None),_occurrence_from_row,"list_waiting_answer_occurrences")
        if records:
            self._invalidate_waiting_answer_empty(owner_id)
        else:
            self._remember_empty_waiting_answers(owner_id,generation)
        return records
    async def claim_occurrence(self, owner_id, task_id, occurrence_key, *, occurrence=None):
        current=(
            await self.get_occurrence(owner_id,task_id,occurrence_key)
            if occurrence is None
            else _matching_occurrence(occurrence, owner_id, task_id, occurrence_key)
        )
        if not current or current.status not in {"claimed","retry_pending","interrupted"}:return None
        now=_now().isoformat()
        try:
            result=await self._run(lambda:self._client.table("ai_task_occurrences").update({"status":"running","claimed_at":current.claimed_at.isoformat() if current.claimed_at else now,"started_at":now,"updated_at":now}).eq("task_id",task_id).eq("occurrence_key",occurrence_key).eq("owner_id",owner_id).eq("status",current.status).execute())
        except Exception as exc:
            self._degrade("Supabase occurrence claim failed; using fallback: %s",exc)
            claimed=await self._fallback_for(
                "claim_occurrence",
                lambda: self._fallback.claim_occurrence(owner_id,task_id,occurrence_key),
            )
            self._invalidate_for_occurrence_change(owner_id,current.status,"running")
            return claimed
        row=getattr(result,"data",None);self._mark_supabase_ok()
        if not row:return None
        self._invalidate_for_occurrence_change(owner_id,current.status,"running")
        return _occurrence_from_row(row[0] if isinstance(row,list) else row)
    async def _occurrence_transition_write(self, owner_id, task_id, occurrence_key, current_status, outgoing):
        """One CAS update: only the row still in ``current_status`` may move."""
        return await self._run(lambda:self._client.table("ai_task_occurrences").update(outgoing).eq("task_id",task_id).eq("occurrence_key",occurrence_key).eq("owner_id",owner_id).eq("status",current_status).execute())
    async def transition_occurrence(self, owner_id, task_id, occurrence_key, status, *, current=None, **updates):
        if current is None:
            current=await self.get_occurrence(owner_id,task_id,occurrence_key)
        else:
            current=_matching_occurrence(current, owner_id, task_id, occurrence_key)
        if not current:return None
        if status not in OCCURRENCE_STATUSES or status not in _ALLOWED_OCCURRENCE_TRANSITIONS[current.status]:raise ValueError("invalid occurrence status transition")
        immutable={"action_snapshot","occurrence_key","task_id","owner_id","definition_version","scheduled_for","model_routing"}
        if immutable.intersection(updates):raise ValueError("immutable occurrence field")
        candidate={**current.as_dict(),**updates,"status":status};_validate_occurrence_input(candidate);outgoing={k:_serialize(v) for k,v in updates.items()};outgoing["status"]=status;outgoing["updated_at"]=_now().isoformat()
        old_retry_at=current.retry_at;new_retry_at=candidate.get("retry_at")
        if status in _TERMINAL_OCCURRENCE_STATUSES:outgoing.setdefault("finished_at",_now().isoformat())
        try:
            result=await self._occurrence_transition_write(owner_id,task_id,occurrence_key,current.status,outgoing)
        except (ValueError,TypeError):raise
        except Exception as exc:
            # A schema-cache drift on the OPTIONAL diagnostics column must
            # not cost the durable STATE transition (live: an occurrence whose
            # actions already ran could not be marked succeeded, so recovery
            # reported a false failure — and a retry could repeat a completed
            # Telegram side effect). The status change is retried without the
            # audit field; if that also fails the store is honestly degraded.
            result=None
            drifted=_drifted_optional_audit_field(exc,outgoing) if status!=current.status else None
            if drifted is not None:
                trimmed={k:v for k,v in outgoing.items() if k!=drifted}
                try:
                    result=await self._occurrence_transition_write(owner_id,task_id,occurrence_key,current.status,trimmed)
                except asyncio.CancelledError:raise
                except Exception:result=None
                if result is not None:
                    if not self._audit_drop_announced:
                        self._audit_drop_announced=True
                        logger.warning(
                            "TASK_OCCURRENCE_AUDIT_FIELD_DROPPED repository=%s column=%s status=%s "
                            "exception=%s detail=%s durable_state_transition=persisted",
                            type(self).__name__,drifted,status,type(exc).__name__,str(exc)[:160],
                        )
            if result is None:
                self._degrade("Supabase occurrence transition failed; using fallback: %s",exc)
                moved=await self._fallback_for(
                    "transition_occurrence",
                    lambda: self._fallback.transition_occurrence(
                        owner_id,task_id,occurrence_key,status,**updates
                    ),
                )
                self._invalidate_for_occurrence_change(
                    owner_id,current.status,status,
                    old_retry_at=old_retry_at,new_retry_at=new_retry_at,
                )
                return moved
        row=getattr(result,"data",None);self._mark_supabase_ok()
        if not row:return None
        self._invalidate_for_occurrence_change(
            owner_id,current.status,status,
            old_retry_at=old_retry_at,new_retry_at=new_retry_at,
        )
        return _occurrence_from_row(row[0] if isinstance(row,list) else row)
    async def resume_waiting_for_answer(self, owner_id, task_id, occurrence_key, *, answer, answer_metadata):
        """The ONE resume edge for a parked question: ONE CAS write consumes it.

        ``waiting_answer -> retry_pending`` is applied ONLY to the row that is
        still parked (the ``.eq("status", ...)`` CAS guard is the duplicate
        guard): the persisted metadata carries the bounded answer, the
        question run's ``succeeded`` record, and the eligibility pair
        (``retry_pending`` + ``retry_at`` = the write's own now) — so the
        wake loop resumes the SAME occurrence through the existing claim
        path. A racing second reply loses the CAS and returns None; it can
        never execute the downstream chain twice. ``updated_at`` is the
        authoritative write instant, so a stale/absent client clock can
        never corrupt the eligibility boundary.
        """
        current=await self.get_occurrence(owner_id,task_id,occurrence_key)
        if not current or current.status!=WAITING_ANSWER_STATUS:return None
        now=_now().isoformat()
        outgoing={k:_serialize(v) for k,v in answer_metadata.items()}
        outgoing["error_metadata"]={};outgoing["status"]="retry_pending";outgoing["retry_at"]=now;outgoing["finished_at"]=None;outgoing["updated_at"]=now
        try:
            result=await self._run(lambda:self._client.table("ai_task_occurrences").update(outgoing).eq("task_id",task_id).eq("occurrence_key",occurrence_key).eq("owner_id",owner_id).eq("status",WAITING_ANSWER_STATUS).execute())
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._degrade("Supabase answer-resume failed; using fallback: %s",exc)
            resumed=await self._fallback_for(
                "resume_waiting_for_answer",
                lambda: self._fallback.resume_waiting_for_answer(
                    owner_id,task_id,occurrence_key,
                    answer=answer,answer_metadata=answer_metadata,
                ),
            )
            self._invalidate_for_occurrence_change(
                owner_id,WAITING_ANSWER_STATUS,"retry_pending",
                old_retry_at=current.retry_at,new_retry_at=outgoing.get("retry_at"),
            )
            return resumed
        row=getattr(result,"data",None);self._mark_supabase_ok()
        if not row:return None
        self._invalidate_for_occurrence_change(
            owner_id,WAITING_ANSWER_STATUS,"retry_pending",
            old_retry_at=current.retry_at,new_retry_at=outgoing.get("retry_at"),
        )
        return _occurrence_from_row(row[0] if isinstance(row,list) else row)

    def _step_payload(self, owner_id, payload):
        value={**payload,"owner_id":owner_id};_validate_step_input(value);return {k:_serialize(v) for k,v in value.items() if k not in {"id","created_at","updated_at"}}
    async def create_steps(self, owner_id, task_id, titles):
        """Append steps to ONE todo in ONE statement (all rows or none).

        One multi-row INSERT is a single PostgreSQL statement, so a rejected
        title or a transport failure leaves the todo with NO half-added step
        list. Positions continue from the current maximum inside the caller's
        serialized section (see ``TaskManagementService.add_steps``), and the
        ``UNIQUE (task_id, position)`` constraint makes a duplicated order
        structurally impossible even if that serialization is ever removed.
        """
        titles=list(titles)
        try:
            existing=await self.list_steps(owner_id,int(task_id))
            position=max([r.position for r in existing] or [0])
            if position+len(titles)>MAX_STEPS_PER_TODO:raise ValueError(f"a todo holds at most {MAX_STEPS_PER_TODO} steps")
            payloads=[self._step_payload(owner_id,{"task_id":int(task_id),"position":position+index+1,"title":title,"status":"active","version":1}) for index,title in enumerate(titles)]
            if not payloads:return []
            logger.info("TODO_STEP_PERSIST_CREATE_ATTEMPT repository=%s owner_id=%s task_id=%s count=%s", type(self).__name__, owner_id, task_id, len(payloads))
            result=await self._run(lambda:self._client.table("todo_steps").insert(payloads).execute());rows=getattr(result,"data",None)
            if not rows or len(rows)!=len(payloads):raise RuntimeError("Supabase step insert returned no rows")
            self._mark_supabase_ok()
            return [_step_from_row(row) for row in rows]
        except (ValueError,TypeError):raise
        except Exception as exc:
            self._degrade("Supabase step insert failed; using fallback: %s",exc)
            return [self._annotate_fallback(record) for record in await self._fallback.create_steps(owner_id,int(task_id),titles)]
    async def list_steps(self, owner_id, task_id):
        try:
            result=await self._run(lambda:self._client.table("todo_steps").select("*").eq("owner_id",owner_id).eq("task_id",task_id).order("position").execute())
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._degrade("Supabase step list failed; using fallback: %s",exc)
            return await self._fallback.list_steps(owner_id,task_id)
        self._mark_supabase_ok()
        return _map_rows(getattr(result,"data",None),_step_from_row,"list_steps")
    async def get_step(self, owner_id, step_id):
        try:
            result=await self._run(lambda:self._client.table("todo_steps").select("*").eq("id",step_id).eq("owner_id",owner_id).maybe_single().execute())
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._degrade("Supabase step read failed; using fallback: %s",exc)
            return await self._fallback.get_step(owner_id,step_id)
        self._mark_supabase_ok()
        return _map_record(getattr(result,"data",None),_step_from_row,"get_step")
    async def update_step(self, owner_id, step_id, expected_version, updates):
        current=await self.get_step(owner_id,step_id)
        if current is None or current.version!=expected_version:return None
        for key in ("id","task_id","owner_id","position","created_at"):
            if key in updates:raise ValueError("immutable step field")
        target=str(updates.get("status",current.status))
        if target not in STEP_STATUSES:raise ValueError("invalid step status")
        merged={**current.as_dict(),**updates,"status":target};_validate_step_input(merged)
        outgoing={k:_serialize(v) for k,v in updates.items() if k!="status"}
        outgoing["status"]=target
        outgoing["completed_at"]=_serialize((current.completed_at or _now()) if target=="completed" else None)
        outgoing["version"]=expected_version+1
        try:
            result=await self._run(lambda:self._client.table("todo_steps").update(outgoing).eq("id",step_id).eq("owner_id",owner_id).eq("version",expected_version).execute());row=getattr(result,"data",None);self._mark_supabase_ok()
            return _step_from_row(row[0] if isinstance(row,list) else row) if row else None
        except (ValueError,TypeError):raise
        except Exception as exc:self._degrade("Supabase step update failed; using fallback: %s",exc);return self._annotate_fallback(await self._fallback.update_step(owner_id,step_id,expected_version,updates))
    async def delete_step(self, owner_id, step_id, expected_version):
        """Remove ONE step under CAS; False means nothing was removed."""
        current=await self.get_step(owner_id,step_id)
        if current is None or current.version!=expected_version:return False
        try:
            result=await self._run(lambda:self._client.table("todo_steps").delete().eq("id",step_id).eq("owner_id",owner_id).eq("version",expected_version).execute())
        except asyncio.CancelledError:raise
        except Exception as exc:
            self._degrade("Supabase step delete failed; using fallback: %s",exc)
            return await self._fallback.delete_step(owner_id,step_id,expected_version)
        rows=getattr(result,"data",None);self._mark_supabase_ok()
        return bool(rows)

    # ── Scheduled History state (Phase 3B) ──────────────────────────────────

    async def create_history_schedule(self, owner_id, task_id, peer_id, *, baseline_cursor=0):
        """Create the one owner+peer state, refusing a live existing owner.

        A legacy ``deleted`` row is repaired in place (same id, reset cursors and
        summary, revision/version advanced); any other status refuses the create.
        The unique ``(owner_id, peer_id)`` constraint is the durable backstop.
        """
        task=await self.get_task(owner_id,int(task_id))
        if task is None: raise ValueError("task not found for owner")
        if self._fallback_active:
            # The owning task could only be read from process memory: the
            # durable store is already unconfirmed, so a create must not
            # proceed against it (and must never write a memory-only row).
            raise HistoryStorageUnavailable(HISTORY_UNAVAILABLE_MESSAGE)
        baseline=_cursor_value(baseline_cursor,"baseline_cursor")
        payload={"task_id":int(task_id),"owner_id":owner_id,"peer_id":int(peer_id),"status":"active","baseline_cursor":baseline,"scanned_cursor":baseline,"summarized_cursor":baseline,"summary":"","revision":0,"version":1,"last_error":"","last_error_at":None,"last_committed_at":None}
        _validate_history_schedule_input({**payload,"id":1,"created_at":_now(),"updated_at":_now()})
        try:
            existing=await self.get_history_schedule_by_peer(owner_id,int(peer_id))
            if existing is not None:
                return await self._repair_deleted_history_schedule(existing,task_id,baseline) if existing.status=="deleted" else None
            result=await self._run(lambda:self._client.table("history_schedules").insert(payload).execute());row=getattr(result,"data",None)
            if not row: raise RuntimeError("Supabase history schedule insert returned no row")
            self._mark_supabase_ok()
            return _history_schedule_from_row(row[0] if isinstance(row,list) else row)
        except (ValueError,TypeError): raise
        except asyncio.CancelledError: raise
        except Exception as exc:
            # A concurrent create may have won the unique constraint between the
            # read above and this insert; a live row still refuses, a deleted
            # row is repaired explicitly.
            try: existing=await self.get_history_schedule_by_peer(owner_id,int(peer_id))
            except HistoryStorageUnavailable: raise
            if existing is not None:
                return await self._repair_deleted_history_schedule(existing,task_id,baseline) if existing.status=="deleted" else None
            self._history_unavailable("Supabase history schedule create failed: %s",exc)
    async def _repair_deleted_history_schedule(self, current, task_id, baseline):
        """Explicitly reuse a legacy ``deleted`` row for a new owning task."""
        now=_now()
        outgoing={"task_id":int(task_id),"status":"active","baseline_cursor":baseline,"scanned_cursor":baseline,"summarized_cursor":baseline,"summary":"","revision":current.revision+1,"version":current.version+1,"last_error":"","last_error_at":None,"last_committed_at":None,"updated_at":_serialize(now)}
        try:
            result=await self._run(lambda:self._client.table("history_schedules").update(outgoing).eq("id",current.id).eq("owner_id",current.owner_id).eq("version",current.version).execute());row=getattr(result,"data",None)
        except asyncio.CancelledError: raise
        except Exception as exc:
            self._history_unavailable("Supabase history schedule repair failed: %s",exc)
        self._mark_supabase_ok()
        return _history_schedule_from_row(row[0] if isinstance(row,list) else row) if row else None
    async def get_history_schedule(self, owner_id, task_id):
        try:
            result=await self._run(lambda:self._client.table("history_schedules").select("*").eq("owner_id",owner_id).eq("task_id",int(task_id)).order("id").limit(1).execute())
        except asyncio.CancelledError: raise
        except Exception as exc:
            occurrence_trace(
                "repository_read_result", operation="get_history_schedule",
                outcome="durable_error", exception=type(exc).__name__,
            )
            self._history_unavailable("Supabase history schedule read failed: %s",exc)
        self._mark_supabase_ok()
        rows=getattr(result,"data",None) or []
        record=_map_record(rows[0],_history_schedule_from_row,"get_history_schedule") if rows else None
        occurrence_trace(
            "repository_read_result", operation="get_history_schedule",
            outcome="found" if record is not None else "missing",
            version=record.version if record is not None else "-",
            status=record.status if record is not None else "-",
        )
        return record
    async def get_history_schedule_by_peer(self, owner_id, peer_id):
        try:
            result=await self._run(lambda:self._client.table("history_schedules").select("*").eq("owner_id",owner_id).eq("peer_id",int(peer_id)).maybe_single().execute())
        except asyncio.CancelledError: raise
        except Exception as exc:
            self._history_unavailable("Supabase history schedule peer read failed: %s",exc)
        self._mark_supabase_ok()
        return _map_record(
            getattr(result,"data",None),_history_schedule_from_row,
            "get_history_schedule_by_peer",
        )
    async def list_history_schedules(self, owner_id, *, limit=6, offset=0):
        """Deterministic owner-scoped page of durable History states.

        Ordered by the row id, limited by an explicit page, and filtered away
        from the legacy ``deleted`` repair status. No count query and no
        process-memory substitute: an unavailable store fails closed.
        """
        limit,offset=_history_list_bounds(limit,offset)
        try:
            result=await self._run(lambda:self._client.table("history_schedules").select("*").eq("owner_id",owner_id).neq("status","deleted").order("id").range(offset,offset+limit-1).execute())
        except asyncio.CancelledError: raise
        except Exception as exc:
            self._history_unavailable("Supabase history schedule list failed: %s",exc)
        self._mark_supabase_ok()
        return _map_rows(
            getattr(result,"data",None),_history_schedule_from_row,
            "list_history_schedules",
        )
    async def commit_history_success(self, owner_id, peer_id, *, expected_version, summary, scanned_cursor, summarized_cursor, status=None):
        """Atomically persist summary + cursors + revision under ONE CAS write."""
        current=await self.get_history_schedule_by_peer(owner_id,int(peer_id))
        if current is None:
            occurrence_trace(
                "repository_cas_result", operation="commit_history_success",
                outcome="missing", expected_version=expected_version,
            )
            return None
        if current.version!=expected_version:
            occurrence_trace(
                "repository_cas_result", operation="commit_history_success",
                outcome="stale", expected_version=expected_version,
                row_version=current.version,
            )
            return None
        _bounded_text(summary,MAX_HISTORY_SUMMARY_BYTES,"summary")
        scanned=_cursor_value(scanned_cursor,"scanned_cursor"); summarized=_cursor_value(summarized_cursor,"summarized_cursor")
        target=current.status if status is None else status
        if target not in HISTORY_SCHEDULE_WRITABLE_STATUSES: raise ValueError("invalid history schedule status")
        if not summary.strip() and summary != current.summary: raise ValueError("an empty summary cannot replace the previous summary")
        if scanned<current.scanned_cursor or summarized<current.summarized_cursor: raise ValueError("history cursors are monotonic")
        if not (current.baseline_cursor<=summarized<=scanned): raise ValueError("cursors must satisfy baseline <= summarized <= scanned")
        now=_now()
        outgoing={"summary":summary,"scanned_cursor":scanned,"summarized_cursor":summarized,"status":target,"revision":current.revision+1,"version":expected_version+1,"last_error":"","last_error_at":None,"last_committed_at":now,"updated_at":now}
        _validate_history_schedule_input({**current.as_dict(),**outgoing})
        # PostgREST/httpx encodes the payload with ``json.dumps``: a raw
        # ``datetime`` raises TypeError before the request is sent. Validation
        # accepts both shapes (rows are parsed back to datetimes), so the wire
        # payload is serialized explicitly here, exactly like every ai_tasks
        # write does with ``_serialize``.
        outgoing={key:_serialize(value) for key,value in outgoing.items()}
        try:
            result=await self._run(lambda:self._client.table("history_schedules").update(outgoing).eq("owner_id",owner_id).eq("peer_id",int(peer_id)).eq("version",expected_version).execute());row=getattr(result,"data",None);self._mark_supabase_ok()
            committed=_history_schedule_from_row(row[0] if isinstance(row,list) else row) if row else None
            occurrence_trace(
                "repository_cas_result", operation="commit_history_success",
                outcome="committed" if committed is not None else "cas_conflict",
                old_version=expected_version,
                new_version=committed.version if committed is not None else "-",
                old_revision=current.revision,
                new_revision=committed.revision if committed is not None else "-",
            )
            return committed
        except (ValueError,TypeError): raise
        except asyncio.CancelledError: raise
        except Exception as exc:
            occurrence_trace(
                "repository_cas_result", operation="commit_history_success",
                outcome="durable_error", exception=type(exc).__name__,
            )
            self._history_unavailable("Supabase history commit failed: %s",exc)
    async def advance_history_scan(self, owner_id, peer_id, *, expected_version, scanned_cursor):
        """Persist ONLY a scanned-cursor advance under ONE CAS write.

        Safe-skip batches must not fabricate a content revision: the payload
        deliberately omits summary, summarized_cursor, revision,
        last_committed_at and failure metadata.
        """
        current=await self.get_history_schedule_by_peer(owner_id,int(peer_id))
        if current is None:
            occurrence_trace(
                "repository_cas_result", operation="advance_history_scan",
                outcome="missing", expected_version=expected_version,
            )
            return None
        if current.version!=expected_version:
            occurrence_trace(
                "repository_cas_result", operation="advance_history_scan",
                outcome="stale", expected_version=expected_version,
                row_version=current.version,
            )
            return None
        scanned=_cursor_value(scanned_cursor,"scanned_cursor")
        if scanned<current.scanned_cursor: raise ValueError("history cursors are monotonic")
        if not (current.baseline_cursor<=current.summarized_cursor<=scanned): raise ValueError("cursors must satisfy baseline <= summarized <= scanned")
        now=_now(); outgoing={"scanned_cursor":scanned,"version":expected_version+1,"updated_at":now}
        _validate_history_schedule_input({**current.as_dict(),**outgoing})
        # PostgREST/httpx encodes the payload with ``json.dumps``: a raw
        # ``datetime`` raises TypeError before the request is sent. Validation
        # accepts both shapes (rows are parsed back to datetimes), so the wire
        # payload is serialized explicitly here, exactly like every ai_tasks
        # write does with ``_serialize``.
        outgoing={key:_serialize(value) for key,value in outgoing.items()}
        try:
            result=await self._run(lambda:self._client.table("history_schedules").update(outgoing).eq("owner_id",owner_id).eq("peer_id",int(peer_id)).eq("version",expected_version).execute());row=getattr(result,"data",None);self._mark_supabase_ok()
            committed=_history_schedule_from_row(row[0] if isinstance(row,list) else row) if row else None
            occurrence_trace(
                "repository_cas_result", operation="advance_history_scan",
                outcome="committed" if committed is not None else "cas_conflict",
                old_version=expected_version,
                new_version=committed.version if committed is not None else "-",
                revision_unchanged=True,
            )
            return committed
        except (ValueError,TypeError): raise
        except asyncio.CancelledError: raise
        except Exception as exc:
            occurrence_trace(
                "repository_cas_result", operation="advance_history_scan",
                outcome="durable_error", exception=type(exc).__name__,
            )
            self._history_unavailable("Supabase history scan advance failed: %s",exc)
    async def record_history_failure(self, owner_id, peer_id, *, expected_version, error, status=None):
        """Record error metadata only; summary and both cursors are untouched."""
        current=await self.get_history_schedule_by_peer(owner_id,int(peer_id))
        if current is None:
            occurrence_trace(
                "repository_cas_result", operation="record_history_failure",
                outcome="missing", expected_version=expected_version,
            )
            return None
        if current.version!=expected_version:
            occurrence_trace(
                "repository_cas_result", operation="record_history_failure",
                outcome="stale", expected_version=expected_version,
                row_version=current.version,
            )
            return None
        _bounded_text(error,MAX_HISTORY_ERROR_BYTES,"last_error")
        if not error.strip(): raise ValueError("a failure needs a nonblank error")
        target=current.status if status is None else status
        if target not in HISTORY_SCHEDULE_WRITABLE_STATUSES: raise ValueError("invalid history schedule status")
        now=_now(); outgoing={"last_error":error,"last_error_at":now,"status":target,"version":expected_version+1,"updated_at":now}
        _validate_history_schedule_input({**current.as_dict(),**outgoing})
        # PostgREST/httpx encodes the payload with ``json.dumps``: a raw
        # ``datetime`` raises TypeError before the request is sent. Validation
        # accepts both shapes (rows are parsed back to datetimes), so the wire
        # payload is serialized explicitly here, exactly like every ai_tasks
        # write does with ``_serialize``.
        outgoing={key:_serialize(value) for key,value in outgoing.items()}
        try:
            result=await self._run(lambda:self._client.table("history_schedules").update(outgoing).eq("owner_id",owner_id).eq("peer_id",int(peer_id)).eq("version",expected_version).execute());row=getattr(result,"data",None);self._mark_supabase_ok()
            recorded=_history_schedule_from_row(row[0] if isinstance(row,list) else row) if row else None
            occurrence_trace(
                "repository_cas_result", operation="record_history_failure",
                outcome="recorded" if recorded is not None else "cas_conflict",
                old_version=expected_version,
                new_version=recorded.version if recorded is not None else "-",
                revision_unchanged=True,
            )
            return recorded
        except (ValueError,TypeError): raise
        except asyncio.CancelledError: raise
        except Exception as exc:
            occurrence_trace(
                "repository_cas_result", operation="record_history_failure",
                outcome="durable_error", exception=type(exc).__name__,
            )
            self._history_unavailable("Supabase history failure write failed: %s",exc)
    async def reset_history_summary(self, owner_id, peer_id, *, expected_version):
        """Explicit owner-authorized reset: drop content coverage, keep cursors."""
        current=await self.get_history_schedule_by_peer(owner_id,int(peer_id))
        if current is None:
            occurrence_trace(
                "repository_cas_result", operation="reset_history_summary",
                outcome="missing", expected_version=expected_version,
            )
            return None
        if current.version!=expected_version:
            occurrence_trace(
                "repository_cas_result", operation="reset_history_summary",
                outcome="stale", expected_version=expected_version,
                row_version=current.version,
            )
            return None
        now=_now(); outgoing={"summary":"","summarized_cursor":current.scanned_cursor,"revision":current.revision+1,"version":expected_version+1,"last_error":"","last_error_at":None,"last_committed_at":now,"updated_at":now}
        _validate_history_schedule_input({**current.as_dict(),**outgoing})
        # PostgREST/httpx encodes the payload with ``json.dumps``: a raw
        # ``datetime`` raises TypeError before the request is sent. Validation
        # accepts both shapes (rows are parsed back to datetimes), so the wire
        # payload is serialized explicitly here, exactly like every ai_tasks
        # write does with ``_serialize``.
        outgoing={key:_serialize(value) for key,value in outgoing.items()}
        try:
            result=await self._run(lambda:self._client.table("history_schedules").update(outgoing).eq("owner_id",owner_id).eq("peer_id",int(peer_id)).eq("version",expected_version).execute());row=getattr(result,"data",None);self._mark_supabase_ok()
            committed=_history_schedule_from_row(row[0] if isinstance(row,list) else row) if row else None
            occurrence_trace(
                "repository_cas_result", operation="reset_history_summary",
                outcome="committed" if committed is not None else "cas_conflict",
                old_version=expected_version,
                new_version=committed.version if committed is not None else "-",
                old_revision=current.revision,
                new_revision=committed.revision if committed is not None else "-",
            )
            return committed
        except (ValueError,TypeError): raise
        except asyncio.CancelledError: raise
        except Exception as exc:
            occurrence_trace(
                "repository_cas_result", operation="reset_history_summary",
                outcome="durable_error", exception=type(exc).__name__,
            )
            self._history_unavailable("Supabase history reset failed: %s",exc)

def get_task_repository():
    """Return the process-wide task repository (single authority).

    The RepositoryManager owns the one task repository instance; the
    scheduler and the AI tool/service layer must share it so a Supabase
    outage degrades to ONE in-memory fallback instead of two divergent
    copies (tasks created through the tools must be visible to the
    scheduler and vice versa).
    """
    from backend.ai.database.manager import get_repository_manager
    return get_repository_manager().task
