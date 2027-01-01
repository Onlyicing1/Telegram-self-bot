"""Deterministic task creation boundary for authorized callers."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from backend.ai.database.task_repository import (
    MAX_STEPS_PER_ADD,
    MAX_STEPS_PER_TODO,
    TaskRecord,
    TaskRepository,
    TODO_SCHEDULE_TYPE,
    normalize_step_title,
)
from backend.ai import language as language_ai
from backend.ai.preparation_policy import CONTENT_FIELDS, derive_policy
from backend.ai.scheduling import (
    EVENT_SCOPE_KEY,
    ScheduleError,
    advance_interval,
    next_occurrence,
    parse_schedule,
)
from backend.ai.task_candidate import TaskCandidate
from backend.ai.task_contract import (
    CONDITION_KEY,
    AIInstruction,
    OWNER_ONLY_TASK_ACTIONS,
    SCHEDULED_HISTORY_ACTION,
    action_reference_error,
    is_action_reference,
    question_chain_error,
    resolve_action_waits,
    resolve_conditions,
    validate_ai_instruction,
)
from backend.ai.task_trace import (
    bound_text,
    history_creation_scope,
    history_creation_trace,
    task_trace,
)
from backend.ai.tools.base import (
    declared_any_arguments,
    declared_required_arguments,
    requires_owner_confirmation,
    requires_reply_context,
)

logger = logging.getLogger(__name__)

#: The wizard's own AI-content marker. Only instructions it composes are
#: extended with the frozen global language.
WIZARD_GENERATION_CLAUSE = "randomly generated"


def _creation_trace(stage: str, **fields: Any) -> None:
    # Correlated AI_TASK_TRACE record when a create_task request is bound;
    # silent for direct service callers (tests, .task command without a trace).
    task_trace(stage, **fields)


class TaskCreationError(ValueError):
    """Candidate task data is invalid or cannot be scheduled."""


class TaskEventScopeError(TaskCreationError):
    """An Event Task cannot be created or scoped without its creation chat."""


class TaskSemanticCompletenessError(TaskCreationError):
    """A schema-valid candidate lacks grounded user task semantics."""


class HistoryScheduleCreationError(TaskCreationError):
    """The History task/state pair could not be created as one structure."""

    def __init__(
        self, message: str, *, task_id: int = 0, rollback_durable: bool = False,
    ) -> None:
        super().__init__(message)
        self.task_id = task_id
        self.rollback_durable = rollback_durable


_PROFILE_CONTENT_ACTIONS = frozenset({"bio_set_text", "username_set_text"})

# The Todo title bound: the SAME 256-character bound the repository enforces
# for every task label (``_validate_task_input``). Declared here so the todo
# creation boundary refuses an over-long title with an honest message instead
# of relying on the storage layer's error.
MAX_TODO_TITLE_CHARS = 256


def _attached_tool_registry() -> Any | None:
    """The ToolRegistry the runtime has attached, or ``None``.

    Resolved through the ALREADY-constructed Engine (never constructing one):
    a service-only caller has no authoritative registry to consult, and the
    occurrence-time check in ``TaskExecutionCoordinator`` remains the
    defense-in-depth backstop there.
    """
    try:
        from backend.ai.engine.engine import active_engine

        engine = active_engine()
    except Exception:  # noqa: BLE001
        return None
    if engine is None:
        return None
    return getattr(engine, "tool_registry", None)


def _argument_missing(value: Any) -> bool:
    """True when a value cannot satisfy a required action argument."""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, frozenset, dict)):
        return not value
    return False


def _declared_constraint_error(
    action_name: str, argument: str, value: Any, spec: dict[str, Any]
) -> str | None:
    """Enforce the Tool's OWN declared enum/minimum for a required argument."""
    enum = spec.get("enum")
    if isinstance(enum, (list, tuple)) and enum:
        if isinstance(value, str):
            candidate = value.strip().lower()
            allowed: set[Any] = {str(item).strip().lower() for item in enum}
        else:
            candidate = value
            allowed = set(enum)
        if candidate not in allowed:
            return f"action '{action_name}' has an unsupported '{argument}' value"
    if spec.get("type") == "integer":
        # The Tool itself declares the integer contract and coerces with
        # ``coerce_int``; a value it cannot read is missing for its purposes.
        from backend.ai.persian import coerce_int

        number = coerce_int(value)
        if number is None:
            return f"action '{action_name}' requires an integer '{argument}'"
        minimum = spec.get("minimum")
        if isinstance(minimum, (int, float)) and not isinstance(minimum, bool) and number < minimum:
            return f"action '{action_name}' requires '{argument}' >= {minimum}"
    return None


def _action_eligibility_error(
    action: Any, registry: Any | None, *, generation_authorized: bool
) -> str | None:
    """Reject an action a scheduled occurrence could never execute.

    A durable task's actions run later through the registered ToolExecutor
    with no owner present, so each one must be registered, runnable without
    an owner confirmation round-trip or an immediate replied message, and
    carry the arguments its ``Tool.execute()`` contract requires. A content
    argument may be absent only when the task's ``ai_instruction`` authorizes
    per-occurrence generation (the preparation path supplies and validates it
    at execution time).

    The checks read the Tool's OWN declarations (``parameters``,
    ``required_arguments``, ``required_any_arguments``,
    ``requires_reply_context``, ``permission_level``) so there is no second
    action matrix to keep in sync.
    """
    if not isinstance(action, dict):
        return "each action must be an object"
    if CONDITION_KEY in action:
        # A condition declares no tool call: it has no tool to register, no
        # approval round-trip and no reply dependency. Its whole contract —
        # shape, source ownership, branch structure — is proven over the action
        # list by ``resolve_conditions`` (fail closed), never here.
        return None
    name = action.get("name")
    if not isinstance(name, str) or not name.strip():
        return "each action requires a tool name"
    arguments = action.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return "action arguments must be objects"
    if registry is None or not hasattr(registry, "get"):
        # No authoritative registry in this process: registration cannot be
        # judged here, and the coordinator's own registry check still fails
        # the occurrence closed. Never invent a registry to fail against.
        return None
    tool = registry.get(name)
    if tool is None:
        return f"action '{name}' is not a registered tool"
    if requires_owner_confirmation(tool):
        return (
            f"action '{name}' requires owner confirmation that a scheduled "
            "occurrence cannot provide"
        )
    if requires_reply_context(tool):
        return (
            f"action '{name}' requires the immediate replied message that a "
            "scheduled occurrence does not have"
        )
    required = declared_required_arguments(tool)
    required_any = declared_any_arguments(tool)
    if required_any and all(_argument_missing(arguments.get(item)) for item in required_any):
        return f"action '{name}' requires one of: {', '.join(required_any)}"
    schema = getattr(tool, "parameters", None) or {}
    checked = list(required)
    checked.extend(item for item in required_any if item not in set(required))
    for argument in checked:
        value = arguments.get(argument)
        if _argument_missing(value):
            if argument not in set(required):
                continue  # an unchosen alternative of a required-any group
            if generation_authorized and argument in CONTENT_FIELDS:
                continue
            return f"action '{name}' requires the '{argument}' argument"
        if is_action_reference(value):
            # A reference is resolved at execution from a PREVIOUS action's
            # recorded result, so the tool's declared enum/minimum applies to
            # the resolved value then — never to the placeholder. The
            # reference shape itself is validated by ``action_reference_error``
            # over the whole action list right after this loop.
            continue
        spec = schema.get(argument) if isinstance(schema, dict) else None
        if isinstance(spec, dict):
            error = _declared_constraint_error(name, argument, value, spec)
            if error:
                return error
    return None


def _semantic_completeness_error(candidate: dict[str, Any]) -> str | None:
    """Reject empty profile content when no generation contract exists.

    The candidate schema proves shape only. Profile tools deliberately accept
    empty text for generated-per-occurrence content, but that mode is only
    complete when an ``ai_instruction`` is present. A nonblank static profile
    value remains valid through the existing candidate/action contract.
    """
    actions = candidate.get("actions")
    if not isinstance(actions, list):
        return None
    instruction = candidate.get("ai_instruction")
    if instruction is not None and (not isinstance(instruction, str) or not instruction.strip()):
        return "AI instruction is invalid"
    for action in actions:
        if not isinstance(action, dict) or action.get("name") not in _PROFILE_CONTENT_ACTIONS:
            continue
        arguments = action.get("arguments")
        if not isinstance(arguments, dict):
            return "content action arguments are invalid"
        if not (isinstance(instruction, str) and instruction.strip()) and not str(arguments.get("text") or "").strip():
            return "profile content requires explicit content or an AI instruction"
    return None


def initial_next_run(
    schedule_type: str, schedule_payload: dict[str, Any], reference: datetime
) -> datetime | None:
    """Resolve the first boundary of a schedule (ONE implementation).

    Shared by task creation and the task-definition edit path so an edit can
    never compute a different next run than a create for the same schedule.
    Event schedules have no wall-clock time (``None``); a brand-new interval
    schedule has no previous occurrence, so its first run is one interval
    after the reference and the scheduler anchors later occurrences itself.
    """
    parsed = parse_schedule(schedule_type, schedule_payload)
    if schedule_type == "interval":
        interval = getattr(parsed, "interval", None)
        if not isinstance(interval, timedelta) or interval <= timedelta(0):
            raise ScheduleError("interval must be positive")
        return advance_interval(reference, interval, reference)
    return next_occurrence(parsed, reference)


class TaskCreationService:
    def __init__(
        self,
        repository: TaskRepository,
        owner_id: int,
        tool_registry: Any | None = None,
    ) -> None:
        if not isinstance(owner_id, int) or owner_id <= 0:
            raise TaskCreationError("owner identity is required")
        self.repository = repository
        self.owner_id = owner_id
        #: The authoritative action registry. Left unset, the service resolves
        #: the runtime-attached registry; a caller with no runtime registry
        #: (unit/service harness) may inject the real one explicitly.
        self._tool_registry = tool_registry

    async def create_todo(
        self,
        label: str,
        timezone: str,
        reference: datetime,
        steps: list[Any] | tuple[Any, ...] = (),
    ) -> TaskRecord:
        """Create ONE basic Todo through the SAME creation/persistence path.

        A todo is the ONE unscheduled row this table stores: a title, the
        owner's timezone, and nothing the scheduler could ever run (no
        schedule payload, no action, no destination, no next run). It is
        persisted by ``create`` -> ``TaskRepository.create_task`` exactly like
        a scheduled task, so there is no second creation path, no second
        candidate shape and no second persistence call.

        ``steps`` creates the todo's ordered step list in the SAME operation:
        the steps are appended in the order given, in one repository call, and
        a failure removes the todo again instead of leaving a half-created
        structure (there is no generalized transaction framework here — the
        compensating delete is the existing CAS-guarded row removal).

        The title is REQUIRED and never invented: a blank title is rejected
        here instead of being filled with a placeholder. The same holds for
        every step title.
        """
        text = " ".join(str(label or "").split())
        if not text or len(text) > MAX_TODO_TITLE_CHARS:
            raise TaskCreationError(
                "a todo needs a title of at most "
                f"{MAX_TODO_TITLE_CHARS} characters"
            )
        try:
            cleaned = [normalize_step_title(step) for step in steps]
        except ValueError as exc:
            raise TaskCreationError(str(exc)) from exc
        if len(cleaned) > MAX_STEPS_PER_ADD:
            raise TaskCreationError(
                f"at most {MAX_STEPS_PER_ADD} steps can be created at once"
            )
        if len(cleaned) > MAX_STEPS_PER_TODO:
            raise TaskCreationError(
                f"a todo holds at most {MAX_STEPS_PER_TODO} steps"
            )
        zone = str(timezone or "").strip() or "UTC"
        candidate = {
            "label": text,
            "schedule_type": TODO_SCHEDULE_TYPE,
            "schedule": {},
            "timezone": zone,
            "actions": [],
            "notification_destination": {},
            "next_run_at": None,
        }
        task = await self.create(candidate, reference)
        if not cleaned:
            return task
        try:
            await self.repository.create_steps(self.owner_id, task.id, cleaned)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            # ALL-OR-NOTHING: the todo and its steps are ONE structure. The
            # todo row is removed again under its own CAS version rather than
            # leaving a todo without the steps the owner asked for.
            try:
                await self.repository.delete_task(
                    self.owner_id, task.id, task.version
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.warning(
                    "TODO_STEPS_ROLLBACK_FAILED todo_id=%s — the todo may exist "
                    "without its steps",
                    task.id,
                )
            raise TaskCreationError(
                "the todo was not created: its steps could not be saved"
            ) from exc
        return task

    def _freeze_language(self, candidate: dict[str, Any]) -> dict[str, Any]:
        """Freeze the effective generated-content language into the instruction.

        An explicit language already in the instruction is authoritative and is
        left untouched. When the instruction names none, the owner's CURRENT
        global content language is written INTO the instruction, so the task's
        meaning cannot be rewritten by a later preference change and no second
        task-language store exists. Read-only/static actions have no
        instruction and are unaffected.
        """
        instruction = candidate.get("ai_instruction")
        if not isinstance(instruction, str) or not instruction.strip():
            return candidate
        if derive_policy(instruction).language is not None:
            return candidate
        # Only the wizard's OWN composed generation instruction is extended.
        # A natural-language task carries the owner's/model's instruction as the
        # source-fidelity contract requires it, verbatim; rewriting it here
        # would silently change the owner's words. Freezing the language for
        # those tasks needs a durable task-language field, which G2-A must not
        # add — so it is left as written and reported as a limitation.
        if WIZARD_GENERATION_CLAUSE not in instruction.casefold():
            return candidate
        decision = language_ai.resolve(
            global_value=language_ai.global_preference(self.owner_id)
        )
        clause = f", in {decision.label}"
        # Keep any named source at the END of the instruction: the deterministic
        # policy reads the words right after "from", so a clause appended after
        # it would corrupt the source name.
        marker = ", from "
        if marker in instruction:
            index = instruction.index(marker)
            composed = instruction[:index] + clause + instruction[index:]
        else:
            composed = f"{instruction.rstrip(' ,.')}{clause}"
        frozen = dict(candidate)
        frozen["ai_instruction"] = composed
        _creation_trace(
            "language_frozen", language=decision.code, source=decision.source,
        )
        return frozen

    async def create(
        self,
        candidate: dict[str, Any],
        reference: datetime,
        *,
        trusted_owner_actions: frozenset[str] = frozenset(),
        creation_chat_id: int | None = None,
    ) -> TaskRecord:
        started = time.perf_counter()

        def _invalid(reason: str) -> TaskCreationError:
            _creation_trace(
                "rejected", reason=reason,
                elapsed_s=round(time.perf_counter() - started, 2),
            )
            return TaskCreationError(reason)

        _creation_trace(
            "task_validation_start", repo_type=type(self.repository).__name__,
            candidate_fields=len(candidate) if isinstance(candidate, dict) else 0,
        )
        if isinstance(candidate, TaskCandidate):
            candidate = candidate.as_creation_candidate()
        if not isinstance(candidate, dict):
            raise _invalid("task candidate must be an object")
        if not isinstance(reference, datetime) or reference.tzinfo is None:
            raise TaskCreationError("reference datetime must be timezone-aware")
        required = {"label", "schedule_type", "schedule", "timezone", "actions", "notification_destination"}
        allowed = required | {"next_run_at", "ai_instruction", "model_routing"}
        if set(candidate) - allowed:
            raise _invalid(f"unsupported task fields: {sorted(set(candidate) - allowed)}")
        if required - set(candidate):
            raise _invalid(f"missing required task fields: {sorted(required - set(candidate))}")
        candidate = self._freeze_language(candidate)
        semantic_error = _semantic_completeness_error(candidate)
        if semantic_error:
            _creation_trace("semantic_incomplete", reason=semantic_error)
            raise TaskSemanticCompletenessError(semantic_error)
        actions = candidate.get("actions")
        normalized_actions: list[dict[str, Any]] | None = None
        if isinstance(actions, list) and actions:
            registry = (
                self._tool_registry
                if self._tool_registry is not None
                else _attached_tool_registry()
            )
            instruction = candidate.get("ai_instruction")
            generation_authorized = isinstance(instruction, str) and bool(instruction.strip())
            for action in actions:
                action_name = (
                    action.get("name") or action.get("tool")
                    if isinstance(action, dict) else None
                )
                if (
                    isinstance(action_name, str)
                    and action_name in OWNER_ONLY_TASK_ACTIONS
                    and action_name not in trusted_owner_actions
                ):
                    raise _invalid(
                        f"action '{action_name}' is owner-wizard-only and cannot be "
                        "created from an untrusted task candidate"
                    )
                eligibility_error = _action_eligibility_error(
                    action, registry, generation_authorized=generation_authorized
                )
                if eligibility_error:
                    _creation_trace("action_ineligible", reason=eligibility_error)
                    raise _invalid(eligibility_error)
            reference_error = action_reference_error(
                actions, registry, generation_authorized=generation_authorized
            )
            if reference_error:
                _creation_trace("action_ineligible", reason=reference_error)
                raise _invalid(reference_error)
            # The ONE bounded conditional structure of the chain: at most one
            # condition, one contiguous run per branch, the true run first, and
            # a condition that reads a declared chainable field of an EARLIER
            # action of the same task. An invalid condition is a configuration
            # failure — never a silently false branch.
            _, condition_error = resolve_conditions(
                actions, registry, generation_authorized=generation_authorized
            )
            if condition_error:
                _creation_trace("action_ineligible", reason=condition_error)
                raise _invalid(condition_error)
            # The ONE bounded question contract of the chain (SEVERAL
            # ask_owner actions are allowed since Part 3E): every question
            # takes exactly one bounded plain-text argument, no wait boundary
            # may sit before the FIRST question, and a question may live only
            # in a selected branch. An invalid question is a configuration
            # failure — never a silently skipped ask.
            question_error = question_chain_error(actions)
            if question_error:
                _creation_trace("action_ineligible", reason=question_error)
                raise _invalid(question_error)
            # Per-action wait boundaries are part of the durable definition:
            # an absolute one is resolved against the task's own timezone and
            # stored as an absolute instant, so the persisted chain never
            # depends on the timezone again; a relative one is bounded here and
            # resolved once by the execution boundary. Either way the
            # execution boundary re-proves exactly what was stored.
            _, normalized_actions, wait_error = resolve_action_waits(
                actions,
                timezone_name=candidate.get("timezone"),
                reference=reference,
            )
            if wait_error:
                _creation_trace("action_ineligible", reason=wait_error)
                raise _invalid(wait_error)
        if (
            candidate.get("timezone") != candidate["schedule"].get("timezone")
            and candidate["schedule_type"] not in ("interval", "event", TODO_SCHEDULE_TYPE)
        ):
            raise _invalid(
                "task and schedule timezones must match "
                f"(task={candidate.get('timezone')} schedule={candidate['schedule'].get('timezone')})"
            )
        try:
            initial = candidate.get("next_run_at")
            if candidate["schedule_type"] == TODO_SCHEDULE_TYPE:
                # A todo is UNSCHEDULED: there is no boundary to resolve and
                # none may be fabricated (its ``schedule`` is empty on
                # purpose). ``next_run_at`` stays None, and the repository
                # rejects a todo that ever carries one, so the scheduler
                # cannot run it.
                initial = None
            elif candidate["schedule_type"] == "event":
                # Event-triggered tasks have no wall-clock time: next_run_at
                # stays None (the event handler drives executions) and the
                # UI reports the trigger, never a fake run time.
                parse_schedule("event", candidate["schedule"])
                initial = None
            elif initial is None:
                initial = initial_next_run(
                    candidate["schedule_type"], candidate["schedule"], reference
                )
        except (ScheduleError, TypeError, ValueError) as exc:
            _creation_trace("schedule_invalid", schedule_type=str(candidate.get("schedule_type")), error=str(exc)[:120])
            raise TaskCreationError(str(exc)) from exc
        if candidate["schedule_type"] == "event":
            if (
                isinstance(creation_chat_id, bool)
                or not isinstance(creation_chat_id, int)
                or creation_chat_id == 0
            ):
                _creation_trace("rejected", reason="event_scope_missing")
                raise TaskEventScopeError(
                    "Event tasks must be created inside the chat they watch; "
                    "the current chat could not be resolved, so no task was created."
                )
            schedule_payload = dict(candidate["schedule"])
            existing_scope = schedule_payload.get(EVENT_SCOPE_KEY)
            if existing_scope is not None and existing_scope != creation_chat_id:
                _creation_trace("rejected", reason="event_scope_conflict")
                raise TaskEventScopeError(
                    "Event tasks can only watch the chat where they were created; "
                    "the stored scope names a different chat, so no task was created."
                )
            trigger = dict(schedule_payload.get("trigger") or {})
            trigger_chat_id = trigger.get("chat_id")
            if trigger_chat_id is not None and trigger_chat_id != creation_chat_id:
                _creation_trace("rejected", reason="event_scope_conflict")
                raise TaskEventScopeError(
                    "Event tasks can only watch the chat where they were created; "
                    "the trigger names a different chat, so no task was created."
                )
            if trigger_chat_id is None:
                trigger["chat_id"] = creation_chat_id
                schedule_payload["trigger"] = trigger
            schedule_payload[EVENT_SCOPE_KEY] = creation_chat_id
            candidate = {**candidate, "schedule": schedule_payload}
        payload = {key: candidate[key] for key in required}
        if normalized_actions is not None:
            payload["actions"] = normalized_actions
        if candidate.get("model_routing"):
            from backend.ai.task_model_routing import TaskModelRoutingError, normalize_routing
            try:
                payload["model_routing"] = normalize_routing(candidate["model_routing"])
            except TaskModelRoutingError as exc:
                raise _invalid(str(exc)) from exc
        if candidate.get("ai_instruction") is not None:
            instruction = candidate["ai_instruction"]
            if isinstance(instruction, dict):
                if instruction.get("kind") != "ai_instruction":
                    raise TaskCreationError("AI instruction kind is invalid")
                instruction = instruction.get("text")
            payload["ai_instruction"] = validate_ai_instruction(instruction)
        logger.info(
            "TASK_CREATE_PERSIST_ATTEMPT repository=%s owner_id=%s has_ai_instruction=%s",
            type(self.repository).__name__, self.owner_id, bool(payload.get("ai_instruction")),
        )
        payload["next_run_at"] = initial.astimezone(timezone.utc) if isinstance(initial, datetime) and initial.tzinfo else initial
        _creation_trace(
            "task_validation_result", success="true", schema_version="1",
            schedule_type=str(candidate["schedule_type"]),
            actions=len(candidate["actions"]),
            payload_bytes=len(json.dumps(payload, ensure_ascii=False, default=str)),
            next_run_at=(payload["next_run_at"].isoformat() if isinstance(payload["next_run_at"], datetime) else "none"),
        )
        _creation_trace(
            "repository_call", repo_type=type(self.repository).__name__,
            schedule_type=str(candidate["schedule_type"]),
            payload_bytes=len(json.dumps(payload, ensure_ascii=False, default=str)),
        )
        try:
            task = await self.repository.create_task(self.owner_id, payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _creation_trace(
                "repository_error", repo_type=type(self.repository).__name__,
                error_type=type(exc).__name__, error=str(exc)[:200],
            )
            raise
        _creation_trace(
            "persisted", repo_type=type(self.repository).__name__,
            task_id=int(task.id), version=int(task.version),
            next_run_at=(task.next_run_at.isoformat() if task.next_run_at else "none"),
            elapsed_s=round(time.perf_counter() - started, 2),
        )
        return task

    async def _delete_created_history_task(self, task: TaskRecord) -> bool:
        """Compensate exactly the task this call created, under its CAS version.

        ``shield`` keeps the deletion running if the owner's callback is
        cancelled after the task was persisted; the caller still propagates the
        cancellation. The returned boolean is durable deletion only, never a
        memory-only fallback claim.
        """
        history_creation_trace(
            "compensation_started", task_id=task.id, version=task.version
        )
        try:
            result = await asyncio.shield(
                self.repository.delete_task(
                    self.owner_id, task.id, task.version,
                )
            )
        except asyncio.CancelledError:
            history_creation_trace(
                "compensation_result", outcome="cancelled", task_id=task.id
            )
            raise
        except Exception as exc:  # noqa: BLE001 - compensation is best effort
            history_creation_trace(
                "compensation_result", outcome="error", task_id=task.id,
                exception=type(exc).__name__,
            )
            return False
        outcome = str(getattr(result, "outcome", "unknown"))
        durable = bool(getattr(result, "durable", False))
        history_creation_trace(
            "compensation_result",
            outcome="durable_deleted" if durable else outcome,
            durable=durable, task_id=task.id,
            fallback_backend=getattr(result, "fallback_backend", "") or "none",
        )
        return durable

    async def create_history_schedule_task(
        self,
        candidate: TaskCandidate,
        reference: datetime,
        *,
        peer_id: int,
        baseline_cursor: int,
    ) -> tuple[TaskRecord, Any]:
        """Create ONE owner-created History task and its durable state row.

        This is the only History creation boundary. The peer and baseline are
        supplied by the owner wizard, not by the task candidate; the action is
        accepted only through ``trusted_owner_actions``. The task is persisted
        first because ``history_schedules.task_id`` is its child, and any state
        failure removes that exact task under CAS.

        The wrapper owns only the creation trace scope; the implementation
        below is the unchanged two-write + compensation path.
        """
        with history_creation_scope() as trace_id:
            history_creation_trace(
                "creation_service_entered",
                candidate_type=type(candidate).__name__,
                baseline_positive=bool(
                    isinstance(baseline_cursor, int)
                    and not isinstance(baseline_cursor, bool)
                    and baseline_cursor >= 0
                ),
            )
            try:
                task, state = await self._create_history_schedule_task(
                    candidate,
                    reference,
                    peer_id=peer_id,
                    baseline_cursor=baseline_cursor,
                )
            except asyncio.CancelledError:
                history_creation_trace(
                    "creation_result", outcome="cancelled", trace_id=trace_id,
                )
                raise
            except HistoryScheduleCreationError as exc:
                history_creation_trace(
                    "creation_result", outcome="failed",
                    category="history_schedule_creation_error",
                    task_id=exc.task_id,
                    rollback_durable=exc.rollback_durable,
                )
                raise
            except Exception as exc:  # noqa: BLE001 - trace then preserve semantics
                history_creation_trace(
                    "creation_result", outcome="failed",
                    category="unhandled_creation_exception",
                    exception=type(exc).__name__,
                )
                raise
            history_creation_trace(
                "creation_result", outcome="succeeded",
                task_id=task.id, task_version=task.version,
                state_version=state.version, state_revision=state.revision,
            )
            return task, state

    async def _create_history_schedule_task(
        self,
        candidate: TaskCandidate,
        reference: datetime,
        *,
        peer_id: int,
        baseline_cursor: int,
    ) -> tuple[TaskRecord, Any]:
        """The unchanged creation/compensation implementation."""
        if not isinstance(candidate, TaskCandidate):
            history_creation_trace(
                "creation_validation_result", outcome="rejected",
                category="candidate_type_invalid",
            )
            raise TypeError("a History schedule needs a validated TaskCandidate")
        actions = candidate.actions
        if (
            len(actions) != 1
            or not isinstance(actions[0], dict)
            or actions[0].get("name") != SCHEDULED_HISTORY_ACTION
        ):
            history_creation_trace(
                "creation_validation_result", outcome="rejected",
                category="action_set_invalid", action_count=len(actions),
            )
            raise HistoryScheduleCreationError(
                "a History schedule must contain exactly one scheduled_history action"
            )
        if isinstance(peer_id, bool) or not isinstance(peer_id, int) or peer_id == 0:
            history_creation_trace(
                "creation_validation_result", outcome="rejected",
                category="peer_invalid",
            )
            raise HistoryScheduleCreationError("a History schedule needs a real peer")
        if isinstance(baseline_cursor, bool) or not isinstance(baseline_cursor, int) or baseline_cursor < 0:
            history_creation_trace(
                "creation_validation_result", outcome="rejected",
                category="baseline_invalid",
            )
            raise HistoryScheduleCreationError("the History baseline must be a nonnegative message id")
        history_creation_trace(
            "creation_validation_result", outcome="passed",
            action_count=len(actions),
        )

        history_creation_trace("duplicate_check_started")
        try:
            existing = await self.repository.get_history_schedule_by_peer(
                self.owner_id, peer_id,
            )
        except asyncio.CancelledError:
            history_creation_trace(
                "duplicate_check_result", outcome="cancelled",
            )
            raise
        except Exception as exc:  # noqa: BLE001 - trace then preserve semantics
            history_creation_trace(
                "duplicate_check_result", outcome="failed",
                exception=type(exc).__name__, category="durable_store",
            )
            raise
        if existing is not None and existing.status != "deleted":
            history_creation_trace(
                "duplicate_check_result", outcome="duplicate",
                status=existing.status, revision=existing.revision,
            )
            raise HistoryScheduleCreationError(
                "this chat already has a durable History checkpoint; delete its "
                "task before creating another schedule"
            )
        history_creation_trace(
            "duplicate_check_result",
            outcome="reusable_deleted" if existing is not None else "not_found",
        )

        history_creation_trace("task_write_started")
        try:
            task = await self.create(
                candidate, reference,
                trusted_owner_actions=OWNER_ONLY_TASK_ACTIONS,
            )
        except asyncio.CancelledError:
            history_creation_trace("task_write_result", outcome="cancelled")
            raise
        except Exception as exc:  # noqa: BLE001 - trace then preserve semantics
            history_creation_trace(
                "task_write_result", outcome="failed",
                exception=type(exc).__name__,
            )
            raise
        history_creation_trace(
            "task_write_result", outcome="committed",
            task_id=task.id, task_version=task.version,
            backend=str(getattr(task, "fallback_backend", "") or "durable"),
        )
        fallback = str(getattr(task, "fallback_backend", "") or "")
        if fallback:
            history_creation_trace(
                "durable_requirement_result", outcome="refused",
                category="fallback_backend", task_id=task.id,
            )
            rolled_back = await self._delete_created_history_task(task)
            raise HistoryScheduleCreationError(
                "History schedules require durable storage; the task was not kept",
                task_id=0 if rolled_back else int(task.id),
                rollback_durable=rolled_back,
            )

        history_creation_trace(
            "state_write_started", task_id=task.id,
            baseline_positive=bool(baseline_cursor),
        )
        state = None
        try:
            state = await self.repository.create_history_schedule(
                self.owner_id,
                task.id,
                peer_id,
                baseline_cursor=baseline_cursor,
            )
            if state is None:
                history_creation_trace(
                    "state_write_result", outcome="duplicate", task_id=task.id,
                )
                raise HistoryScheduleCreationError(
                    "this chat already has a durable History checkpoint"
                )
            history_creation_trace(
                "state_write_result", outcome="committed", task_id=task.id,
                state_version=state.version, state_revision=state.revision,
            )
            return task, state
        except asyncio.CancelledError:
            history_creation_trace(
                "state_write_result", outcome="cancelled", task_id=task.id,
            )
            await self._delete_created_history_task(task)
            raise
        except Exception as exc:
            history_creation_trace(
                "state_write_result", outcome="failed", task_id=task.id,
                exception=type(exc).__name__, category="durable_store",
            )
            rolled_back = await self._delete_created_history_task(task)
            if isinstance(exc, HistoryScheduleCreationError):
                raise HistoryScheduleCreationError(
                    str(exc),
                    task_id=0 if rolled_back else int(task.id),
                    rollback_durable=rolled_back,
                ) from exc
            raise HistoryScheduleCreationError(
                "the History task was created but its checkpoint could not be saved",
                task_id=0 if rolled_back else int(task.id),
                rollback_durable=rolled_back,
            ) from exc
