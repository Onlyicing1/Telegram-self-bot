"""Execute claimed durable occurrences through the registered tool boundary."""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import re

from backend.ai.database.task_repository import OccurrenceRecord, TaskRepository
from backend.ai.task_contract import (
    ACTION_RUNS_KEY,
    ANSWER_FIELD,
    BRANCH_SKIPPED_STATUS,
    CONDITION_KEY,
    CONDITION_TOOL,
    PENDING_QUESTION_KEY,
    QUESTION_CHAT_ID_KEY,
    QUESTION_MESSAGE_ID_KEY,
    QUESTION_TEXT_KEY,
    QUESTION_TOOL,
    SCHEDULED_HISTORY_ACTION,
    SCHEDULED_OCCURRENCE_EXTRA,
    SCHEDULED_TASK_ID_EXTRA,
    WAITING_ANSWER_STATUS,
    BranchLayout,
    PreparedAction,
    TaskContractError,
    action_reference_error,
    action_runs_from_metadata,
    answer_run_output,
    bounded_action_output,
    branch_name,
    build_action_run,
    build_pending_question,
    condition_run_output,
    evaluate_condition,
    pending_question_from_metadata,
    resolve_action_arguments,
    resolve_action_waits,
    resolve_conditions,
    resolve_relative_waits,
    selected_branch_from_runs,
    validate_prepared_action,
    validate_question_text,
    question_chain_error,
)
from backend.ai.tools.base import (
    declared_consumable_output_fields,
    declared_non_idempotent,
)
from backend.ai.tools.context import ToolContext
from backend.ai.tools.executor import ToolExecutionResult, ToolExecutor
from backend.ai.tools.registry import ToolRegistry
from backend.ai.preparation_policy import (
    CONTENT_FIELDS,
    POLICY_VIOLATION_CODES,
    PreparationPolicy,
    PreparationPolicyError,
    derive_policy,
    strip_attribution_prefix,
    validate_prepared_arguments,
)
from backend.ai.retry import FailureClass, classify_failure, retry_delay, can_retry
from backend.ai.task_trace import occurrence_scope, occurrence_trace
from backend.services.scheduled_message_origin import note_scheduled_send

logger = logging.getLogger(__name__)
MAX_EXECUTION_SECONDS = 60.0
# A scheduled History occurrence performs a bounded history read and provider
# work; its own service timeout is smaller than this outer backstop.
MAX_SCHEDULED_HISTORY_EXECUTION_SECONDS = 240.0
MAX_METADATA_BYTES = 8192
MAX_RESULT_DELIVERY_CHARS = 4000
RESULT_DELIVERY_TIMEOUT_SECONDS = 10.0
MAX_PREPARATION_SECONDS = 45.0
MAX_PREPARATION_ATTEMPTS = 3

_JSON_BLOCK_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)


# Bounded, structured preparation failure categories. They are persisted as an
# occurrence's failure classification instead of the generic ``unclassified``
# the retry classifier produces for any ValueError-derived error, so a failed
# preparation states WHICH stage failed without logging generated content,
# prompts, provider payloads or credentials.
PREPARATION_FAILURE_CATEGORIES = frozenset({
    "provider_failure",
    "empty_response",
    "invalid_json",
    "invalid_action_structure",
    "content_policy_rejected",
    "invalid_model_routing",
    "preparation_failed",
})

#: Provider evidence the manager/adapter already classify: an origin word is
#: persisted, the provider's message never is.
_PROVIDER_FAILURE_ORIGINS = frozenset({
    "authentication", "rate_limit", "model_lookup", "request_validation",
    "server", "timeout", "network", "provider",
})
_DIAGNOSTIC_TOKEN_RE = re.compile(r"[^a-z0-9_]+")


def _bounded_provider_diagnostic(
    value: Any, allowed: frozenset[str] | None = None, *, limit: int = 32
) -> str:
    """A provider-supplied diagnostic WORD, bounded and content-free."""
    token = _DIAGNOSTIC_TOKEN_RE.sub("_", str(value or "").strip().lower())[:limit]
    if allowed is not None and token not in allowed:
        return ""
    return token.strip("_")


#: A persisted attempt record is bounded: the exact order the routing took,
#: without risking the occurrence's metadata size limit. The in-memory log the
#: coordinator uses for exclusion is not bounded here.
_MAX_PERSISTED_PROVIDER_ATTEMPTS = 6


def _attempt_text(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def _normalize_attempt_entries(value: Any) -> list[dict[str, str]]:
    """Normalize a provider attempt log into bounded, content-free entries."""
    entries: list[dict[str, str]] = []
    if not isinstance(value, list):
        return entries
    for item in value:
        if not isinstance(item, dict):
            continue
        provider = _attempt_text(item.get("provider"), 48)
        model = _attempt_text(item.get("model"), 96)
        if not provider or not model or model == "-":
            continue
        entries.append({
            "provider": provider,
            "model": model,
            "outcome": _attempt_text(item.get("outcome"), 32),
            "category": _attempt_text(item.get("category"), 32),
        })
    return entries


def _compact_provider_attempts(attempts: Any) -> list[dict[str, str]]:
    """The LAST bounded attempt entries, in the order the router tried them."""
    return _normalize_attempt_entries(attempts)[-_MAX_PERSISTED_PROVIDER_ATTEMPTS:]


#: One failed execution persists the manager's routing matrix as bounded,
#: content-free evidence. The provider's own message is never stored; only its
#: category and the bounded reason token are.
_MAX_PERSISTED_PROVIDER_MATRIX = 12


def _compact_provider_matrix(matrix: Any) -> list[dict[str, str]]:
    """Bounded matrix entries (provider, model, outcome, category, reason)."""
    entries: list[dict[str, str]] = []
    if not isinstance(matrix, list):
        return entries
    for item in matrix[:_MAX_PERSISTED_PROVIDER_MATRIX]:
        if not isinstance(item, dict):
            continue
        provider = _attempt_text(item.get("provider"), 48)
        outcome = _attempt_text(item.get("outcome"), 32)
        if not provider or not outcome:
            continue
        entry = {
            "provider": provider,
            "model": _attempt_text(item.get("model"), 96) or "-",
            "outcome": outcome,
        }
        category = _attempt_text(item.get("category"), 48)
        # A FAILED candidate's ``reason`` is the provider's own message. The
        # normalized ``category`` already classifies it, so the message is not
        # persisted. SKIP reasons are taxonomy tokens and stay, because they
        # distinguish cooling/not-registered/already-attempted.
        reason = (
            ""
            if outcome == "failed" and category
            else _attempt_text(item.get("reason"), 120)
        )
        if category:
            entry["category"] = category
        if reason:
            entry["reason"] = reason
        entries.append(entry)
    return entries


def _call_supports_keyword(func: Any, keyword: str) -> bool:
    """True when `func` declares `keyword` explicitly (not only **kwargs)."""
    try:
        return keyword in inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False


def _attempts_from_response(
    response: Any, meta: dict[str, Any]
) -> list[dict[str, str]]:
    """The exact candidates one manager response attempted, in order."""
    entries = _normalize_attempt_entries(meta.get("attempted_candidates"))
    if entries:
        return entries
    # A manager that does not publish the detailed record still identifies
    # the serving pair; recording it keeps a multi-round caller from asking
    # that same pair again.
    provider = _attempt_text(getattr(response, "provider_name", ""), 64)
    model = _attempt_text(meta.get("model") or meta.get("requested_model"), 160)
    if provider and model and model != "-":
        return [{
            "provider": provider,
            "model": model,
            "outcome": "success" if getattr(response, "success", False) else "failed",
            "category": _attempt_text(meta.get("failure_type"), 32),
        }]
    return []


class TaskPreparationError(ValueError):
    """Occurrence-time AI argument preparation failed; the action must not run.

    ``category`` and ``stage`` are the bounded, structured diagnosis the
    occurrence persists. ``provider_origin``/``provider_finish_reason`` carry
    the provider's OWN classification (rate limit, model lookup, safety block,
    token truncation) — never its message and never any generated text.
    ``policy_violation`` is the deterministic rule that rejected the content
    (bounded vocabulary), or empty when this failure is not a policy one.
    ``provider_attempts`` is the bounded provider/model attempt order for THIS
    occurrence — the record that proves a failed pair was not retried.
    """

    DEFAULT_CATEGORY = "preparation_failed"

    def __init__(
        self,
        message: str,
        *,
        category: str | None = None,
        stage: str = "preparation",
        provider_origin: str = "",
        provider_finish_reason: str = "",
        policy_violation: str = "",
        attempts: int = 1,
        provider_attempts: Any = None,
        routing_evidence: Any = None,
        provider_matrix: Any = None,
        routing_reason: str = "",
    ) -> None:
        super().__init__(message)
        self.category = category if category in PREPARATION_FAILURE_CATEGORIES else self.DEFAULT_CATEGORY
        self.stage = _bounded_provider_diagnostic(stage) or "preparation"
        self.provider_origin = _bounded_provider_diagnostic(
            provider_origin, _PROVIDER_FAILURE_ORIGINS
        )
        self.provider_finish_reason = _bounded_provider_diagnostic(provider_finish_reason)
        # Only the bounded vocabulary is persisted; anything else is dropped
        # rather than becoming an arbitrary diagnostic string.
        self.policy_violation = (
            policy_violation if policy_violation in POLICY_VIOLATION_CODES else ""
        )
        self.attempts = max(1, int(attempts)) if isinstance(attempts, int) else 1
        self.provider_attempts = _compact_provider_attempts(provider_attempts)
        # The manager's decision record travels WITH the failure so a failed
        # occurrence persists the same evidence a successful one does. Bounded
        # and content-free: ids, outcomes and categories only.
        self.routing_evidence = (
            dict(routing_evidence) if isinstance(routing_evidence, dict) else {}
        )
        self.provider_matrix = _compact_provider_matrix(provider_matrix)
        # The taxonomy names are full words, not 32-char provider tokens.
        self.routing_reason = _bounded_provider_diagnostic(routing_reason, limit=48)


def present_calls(calls: list[dict[str, Any]], instruction: str) -> list[dict[str, Any]]:
    """Apply the task's PRESENTATION contract to validated calls.

    Separation of the two concepts a named-source task carries: source
    IDENTITY is validated on the generated line (preparation, persisted
    metadata, boundary) and the owner-visible FORMATTING is applied here —
    after the last validation and immediately before the ToolExecutor — so a
    source task executes "Don't be afraid…" while still having proven the line
    was attributed to the requested source. Displaying the source is opt-in:
    the label is kept ONLY when the instruction explicitly asked for it.

    The validated calls are never mutated: they remain what is persisted as
    the occurrence's prepared action, so every later re-validation sees the
    same deterministic attributed text. Returns the input unchanged when the
    task requested the visible-source presentation.
    """
    policy = derive_policy(instruction)
    if policy.show_source or not policy.source:
        return calls
    presented: list[dict[str, Any]] = []
    for call in calls:
        arguments = call.get("arguments")
        if not isinstance(arguments, dict):
            presented.append(call)
            continue
        rewritten: dict[str, Any] | None = None
        for field in CONTENT_FIELDS:
            value = arguments.get(field)
            if not isinstance(value, str):
                continue
            visible = strip_attribution_prefix(value, policy.source)
            if visible is None or not visible.strip():
                continue
            if rewritten is None:
                rewritten = dict(arguments)
            rewritten[field] = visible
        presented.append(
            {"name": call.get("name"), "arguments": rewritten}
            if rewritten is not None else call
        )
    return presented


def _load_preparation_json(raw: str) -> Any:
    """Parse the model's JSON, tolerating the common markdown-fence wrapper."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    match = _JSON_BLOCK_RE.search(raw)
    if not match:
        return json.loads(raw)
    return json.loads(match.group(1))


class AIActionPreparator:
    """Resolve AI-generated arguments for one occurrence, fail-closed.

    The model NEVER becomes an execution authority: it receives the stored
    instruction plus the task's own action templates (tool names fixed by the
    task definition) and must return complete arguments for those SAME tools.
    No tool definitions are attached (``tools=[]``), so the provider cannot
    trigger any execution — it can only emit arguments, and only the
    ToolRegistry/ToolExecutor boundary decides what actually runs.

    Generated CONTENT is additionally validated against the deterministic
    policy derived from the instruction (language, length, garbage checks);
    invalid output is regenerated within a bounded attempt count, never
    truncated, never executed.
    """

    def __init__(self, provider_manager: Any) -> None:
        self._providers = provider_manager
        #: The ProviderManager's own bounded routing record for the LAST call:
        #: configured pair, actual pair, whether a fallback ran, why, and the
        #: attempt order. Diagnostics only — never an execution decision.
        self.last_routing_evidence: dict[str, Any] = {}

    async def prepare(
        self,
        instruction: str,
        templates: list[dict[str, Any]],
        *,
        owner_id: int,
        tz_str: str,
        policy: PreparationPolicy | None = None,
        attempted_candidates: list[dict[str, Any]] | None = None,
        routing: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        from backend.ai.providers.base import ProviderResponse

        self.last_routing_evidence = {}
        policy = policy or derive_policy(instruction)
        now = datetime.now(timezone.utc).isoformat()
        messages = [
            {
                "role": "system",
                "content": (
                    "You prepare final arguments for a scheduled task's actions. "
                    "Return ONLY one JSON object: "
                    '{"actions": [{"name": "<tool name>", "arguments": {...}}, ...]} — '
                    "exactly one entry per listed action, in the same order, with the "
                    "SAME tool names. Arguments must be complete and final for THIS "
                    "run. Never include owner ids, chat ids, message ids, phone "
                    "numbers, or any destination. Never invent new tools. No prose, "
                    "no markdown beyond a JSON code fence."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Task instruction: {instruction}\n"
                    + (
                        f"Content requirements (ENFORCED, output is rejected otherwise): {policy.describe()}.\n"
                        if policy.active
                        else ""
                    )
                    + f"Current time (UTC): {now}\n"
                    f"Owner timezone: {tz_str}\n"
                    f"Actions to prepare: {json.dumps(templates, ensure_ascii=False)}"
                ),
            },
        ]
        chat_kwargs: dict[str, Any] = {"tools": []}
        # The attempt log is EXECUTION-scoped and owned by the caller, so the
        # manager excludes exactly the pairs this occurrence already tried.
        if attempted_candidates and _call_supports_keyword(
            self._providers.chat, "attempted_candidates"
        ):
            chat_kwargs["attempted_candidates"] = list(attempted_candidates)
        if routing is not None:
            # A task that stored a manual model passes it through the
            # EXISTING provider seam; auto tasks send nothing.
            chat_kwargs["routing"] = routing
        try:
            response: ProviderResponse = await asyncio.wait_for(
                self._providers.chat(messages, **chat_kwargs),
                timeout=MAX_PREPARATION_SECONDS,
            )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError as exc:
            # Transient provider failure — retryable under the existing contract.
            raise TimeoutError("task preparation provider timed out") from exc
        except Exception as exc:
            raise TaskPreparationError(
                f"task preparation provider failed: {type(exc).__name__}",
                category="provider_failure",
                stage="provider_request",
                provider_origin=type(exc).__name__,
            ) from exc
        response_meta = response.metadata if isinstance(response.metadata, dict) else {}
        attempts = _attempts_from_response(response, response_meta)
        if attempted_candidates is not None and attempts:
            known = {
                (entry.get("provider"), entry.get("model"))
                for entry in attempted_candidates
            }
            for entry in attempts:
                pair = (entry["provider"], entry["model"])
                if pair not in known:
                    attempted_candidates.append(entry)
                    known.add(pair)

        def _reject(category: str) -> None:
            """Mark the pair that SERVED this rejected output.

            A transport success whose content violates the preparation
            contract is a failure of that (provider, model) pair for THIS
            occurrence, so the persisted attempt record must not label it a
            plain success.
            """
            if not attempted_candidates or not attempts:
                return
            served = attempts[-1]
            pair = (served["provider"], served["model"])
            for entry in reversed(attempted_candidates):
                if (entry.get("provider"), entry.get("model")) == pair:
                    entry["outcome"] = category
                    return

        evidence = response_meta.get("routing")
        self.last_routing_evidence = dict(evidence) if isinstance(evidence, dict) else {}
        if not response.success:
            raise TaskPreparationError(
                f"task preparation provider failed: {response.provider_name or 'unknown'}",
                category="provider_failure",
                stage="provider_request",
                provider_origin=str(
                    response_meta.get("failure_origin") or response_meta.get("failure_type") or ""
                ),
                provider_finish_reason=str(response_meta.get("finish_reason") or ""),
                routing_evidence=self.last_routing_evidence,
                provider_matrix=response_meta.get("provider_matrix"),
                routing_reason=str(
                    response_meta.get("failure_reason")
                    or response_meta.get("reason")
                    or ""
                ),
            )
        raw = response.text
        if not isinstance(raw, str) or not raw.strip():
            # A transport success with no content is its own stage: the provider
            # answered, the model produced nothing (e.g. a blocked/truncated
            # candidate the adapter reports as an empty text).
            _reject("empty_response")
            raise TaskPreparationError(
                "task preparation returned no structured output",
                category="empty_response",
                stage="provider_response",
                provider_finish_reason=str(response_meta.get("finish_reason") or ""),
            )
        try:
            value = _load_preparation_json(raw)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _reject("invalid_json")
            raise TaskPreparationError(
                "task preparation returned invalid JSON",
                category="invalid_json",
                stage="parse",
                provider_finish_reason=str(response_meta.get("finish_reason") or ""),
            ) from exc
        if not isinstance(value, dict) or set(value) != {"actions"}:
            raise TaskPreparationError(
                "task preparation output must be {'actions': [...]}",
                category="invalid_action_structure",
                stage="structure",
            )
        actions = value["actions"]
        if not isinstance(actions, list) or len(actions) != len(templates):
            raise TaskPreparationError(
                "task preparation returned the wrong number of actions",
                category="invalid_action_structure",
                stage="structure",
            )
        prepared: list[dict[str, Any]] = []
        for template, action in zip(templates, actions, strict=True):
            if not isinstance(action, dict):
                raise TaskPreparationError(
                    "each prepared action must be an object",
                    category="invalid_action_structure",
                    stage="structure",
                )
            # The model may fill arguments for the task's own tools ONLY; a
            # swapped or invented tool name fails closed here.
            if action.get("name") != template["name"]:
                raise TaskPreparationError(
                    "prepared action tool name does not match the task definition",
                    category="invalid_action_structure",
                    stage="structure",
                )
            arguments = action.get("arguments")
            if not isinstance(arguments, dict):
                raise TaskPreparationError(
                    "prepared action arguments must be an object",
                    category="invalid_action_structure",
                    stage="structure",
                )
            # Every argument the TASK declares must be filled: the model may
            # supply values, never rename or drop a declared argument. Without
            # this a plausible-looking reply ({"content": ...} for a tool that
            # reads "text") would execute the tool with an empty value.
            missing = [key for key in template.get("arguments", {}) if key not in arguments]
            if missing:
                raise TaskPreparationError(
                    "prepared action arguments do not match the task's declared arguments",
                    category="invalid_action_structure",
                    stage="structure",
                )
            try:
                validate_prepared_action({"name": template["name"], "arguments": arguments})
            except TaskContractError as exc:
                raise TaskPreparationError(
                    str(exc),
                    category="invalid_action_structure",
                    stage="structure",
                ) from exc
            try:
                validate_prepared_arguments(arguments, policy)
            except PreparationPolicyError as exc:
                _reject("content_policy_rejected")
                raise TaskPreparationError(
                    f"prepared content violates the task policy: {exc}",
                    category="content_policy_rejected",
                    stage="content_policy",
                    policy_violation=exc.code,
                ) from exc
            prepared.append({"name": template["name"], "arguments": dict(arguments)})
        return prepared

    async def prepare_validated(
        self,
        instruction: str,
        templates: list[dict[str, Any]],
        *,
        owner_id: int,
        tz_str: str,
        attempted_candidates: list[dict[str, Any]] | None = None,
        routing: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Prepare with bounded regeneration until the policy accepts.

        Each provider round validates structure AND content policy; invalid
        output is regenerated (the enforced policy is stated in every
        round's prompt), up to ``MAX_PREPARATION_ATTEMPTS`` total rounds.
        A TimeoutError still propagates (retryable under the existing
        contract); policy/structure rejections consume rounds and fail
        closed when exhausted.
        """
        policy = derive_policy(instruction)
        attempted: list[dict[str, Any]] = []
        last_error: Exception | None = None
        # The FIRST failure that carried routing evidence is the root cause.
        # Later regeneration rounds may only report "already attempted in this
        # execution"; that must not overwrite the real provider failure the
        # execution record needs to explain.
        evidence_error: TaskPreparationError | None = None
        for attempt in range(1, MAX_PREPARATION_ATTEMPTS + 1):
            try:
                return await self.prepare(
                    instruction,
                    templates,
                    owner_id=owner_id,
                    tz_str=tz_str,
                    policy=policy,
                    attempted_candidates=attempted,
                    routing=routing,
                )
            except TaskPreparationError as exc:
                last_error = exc
                if evidence_error is None and (exc.routing_evidence or exc.provider_matrix):
                    evidence_error = exc
                # A structural violation that regeneration cannot fix (tool
                # name swap, wrong action count, renamed argument) must not
                # burn more rounds: only content/parse rejections are worth
                # regenerating.
                if exc.category == "invalid_action_structure":
                    raise
            except TimeoutError:
                raise
        routed = evidence_error or last_error
        raise TaskPreparationError(
            f"task preparation failed after {attempt} attempts: {last_error}",
            category=getattr(last_error, "category", None),
            stage=getattr(last_error, "stage", "preparation"),
            provider_origin=getattr(last_error, "provider_origin", ""),
            provider_finish_reason=getattr(last_error, "provider_finish_reason", ""),
            policy_violation=getattr(last_error, "policy_violation", ""),
            attempts=attempt,
            provider_attempts=attempted,
            routing_evidence=getattr(routed, "routing_evidence", {}),
            provider_matrix=getattr(routed, "provider_matrix", []),
            routing_reason=getattr(routed, "routing_reason", ""),
        )


def _default_preparator() -> AIActionPreparator | None:
    """Resolve the process ProviderManager for the default preparator."""
    try:
        from backend.ai.engine.engine import get_engine
        return AIActionPreparator(get_engine().provider_manager)
    except Exception:
        return None


@dataclass(frozen=True)
class TaskExecutionResult:
    success: bool
    status: str
    action_count: int
    successful_actions: int
    error: str = ""
    metadata: dict[str, Any] | None = None


@dataclass
class _ChainOutcome:
    """The result of executing one occurrence's ordered action chain."""
    results: list[ToolExecutionResult]
    runs: list[dict[str, Any]]
    failed_position: int | None = None
    failure: Any = ""
    skipped: int = 0
    #: Set when the chain reached an action whose durable wait boundary has
    #: not arrived yet: the walk stops there (the action and everything after
    #: it stay ``pending``) and the occurrence parks on that instant.
    paused_at: int | None = None
    paused_until: datetime | None = None
    #: Actions of the branch the chain's condition did NOT select: recorded
    #: ``skipped``, never executed, while the selected branch runs.
    not_selected: int = 0
    #: Set when the outcome of a real side effect is unknown (a lost progress
    #: write, or an ambiguous Telegram timeout). The occurrence stops here and
    #: is reported as uncertain — it is never retried, so a message cannot be
    #: sent twice.
    uncertain_at: int | None = None
    #: Set when the chain reached the ONE question action: the question was
    #: SENT (tool result carries the correlation ids), the walk stops there
    #: (the action stays ``pending``) and the occurrence parks on
    #: ``waiting_answer`` until the owner's correlated reply resumes it.
    asked_at: int | None = None
    question_record: dict[str, Any] | None = None

    @property
    def succeeded(self) -> int:
        return sum(1 for run in self.runs if run["status"] == "succeeded")


def _ordered_runs(state: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    """The recorded runs in action order (positions are validated 1-based)."""
    return [state[position] for position in sorted(state)]


def _succeeded_count(state: dict[int, dict[str, Any]]) -> int:
    """How many actions of this attempt are durably succeeded."""
    return sum(
        1 for run in state.values()
        if isinstance(run, dict) and run.get("status") == "succeeded"
    )


def _recorded_runs(occurrence: OccurrenceRecord) -> tuple[list[dict[str, Any]], str]:
    """``(runs, error)`` — the durable per-action state of THIS occurrence.

    The record is occurrence-scoped by construction (it lives in the
    occurrence's own bounded metadata), so one task can never read another
    task's, another occurrence's, or the owner's previous run's result. A
    malformed record is reported so the caller fails closed instead of
    replaying side effects it cannot account for.
    """
    for metadata in (occurrence.error_metadata, occurrence.result_metadata):
        if isinstance(metadata, dict) and ACTION_RUNS_KEY in metadata:
            try:
                return action_runs_from_metadata(metadata)[0], ""
            except (TaskContractError, TypeError, ValueError) as exc:
                return [], f"invalid_action_record: {exc}"
    return [], ""


def _run_record_mismatch(
    runs: list[dict[str, Any]], calls: list[dict[str, Any]]
) -> str:
    """The recorded runs must describe THIS action snapshot, position by
    position: a record that names another tool is a stale definition, and the
    occurrence fails closed instead of trusting it."""
    for run in runs:
        position = run["position"]
        if position > len(calls) or calls[position - 1]["name"] != run["tool"]:
            return (
                f"invalid_action_record: action {position} was recorded for a "
                "different tool than the occurrence's action"
            )
    return ""


def _parse_wait_instant(value: Any) -> datetime | None:
    """The absolute instant a stored relative wait already resolved to.

    Returns None for anything malformed so the caller can recompute honestly
    instead of trusting an unreadable value. A naive stored instant is UTC,
    exactly like every other stored boundary.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _bounded_metadata(value: dict[str, Any]) -> dict[str, Any]:
    encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode()) > MAX_METADATA_BYTES:
        raise ValueError("execution metadata exceeds bounded size")
    return value


class TaskExecutionCoordinator:
    """Coordinates one claimed occurrence; it never owns scheduling."""

    def __init__(
        self,
        repository: TaskRepository,
        executor: ToolExecutor,
        owner_id: int,
        context: ToolContext,
        client_provider=None,
        preparator: AIActionPreparator | None = None,
        clock=None,
    ) -> None:
        self.repository = repository
        self.executor = executor
        self.owner_id = owner_id
        self.context = context
        self.client_provider = client_provider
        self.preparator = preparator
        #: Wall clock used to resolve a RELATIVE wait. It is read when the
        #: chain REACHES the waiting action, i.e. after the preceding action
        #: returned. The scheduler's ``now`` is the occurrence's start instant
        #: and would shorten the wait by the action's own duration; tests
        #: inject a fixed or advancing clock here.
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _fresh_context(self) -> ToolContext:
        """Return a context bound to the CURRENT self client when a provider
        is available (the supervisor's recovery path rebuilds the client; a
        stale captured client must never execute a scheduled action)."""
        if self.client_provider is None:
            return self.context
        try:
            client = self.client_provider()
        except Exception:
            client = None
        if client is None or client is self.context.client:
            return self.context
        from backend.telegram_api import TelegramAPI
        return ToolContext(
            telegram=TelegramAPI(client),
            owner_id=self.context.owner_id,
            tz_str=self.context.tz_str,
            client=client,
            extra=self.context.extra,
        )

    async def execute(
        self, occurrence: OccurrenceRecord, *, now: datetime | None = None
    ) -> TaskExecutionResult:
        """Execute one claimed occurrence inside its durable trace scope.

        The scope is re-entered here so direct coordinator callers (tests,
        recovery, future call sites) get the same correlation as the
        scheduler. The scheduler's outer scope and this one share the same
        occurrence key; the token is always reset in ``finally``.
        """
        with occurrence_scope(
            occurrence.occurrence_key,
            task_id=occurrence.task_id,
            attempt=occurrence.attempt,
        ):
            occurrence_trace(
                "execution_entered",
                status=occurrence.status,
                owner_match=occurrence.owner_id == self.owner_id,
                action_count=len(occurrence.action_snapshot or []),
            )
            from backend.services.outbound_bandwidth_service import automatic_media_scope

            try:
                # A claimed scheduled occurrence is automatic media egress:
                # the 50% policy tier must never depend on which tool it chose.
                with automatic_media_scope():
                    result = await self._execute_occurrence(occurrence, now=now)
            except asyncio.CancelledError:
                occurrence_trace("execution_cancelled", category="cancelled")
                raise
            except Exception as exc:  # noqa: BLE001 - never hide the real failure
                occurrence_trace(
                    "execution_exception", exception=type(exc).__name__,
                    category="unhandled_execution_exception",
                )
                raise
            occurrence_trace(
                "execution_finished",
                success=result.success,
                status=result.status,
                action_count=result.action_count,
                successful_actions=result.successful_actions,
            )
            return result

    async def _execute_occurrence(
        self, occurrence: OccurrenceRecord, *, now: datetime | None = None
    ) -> TaskExecutionResult:
        if occurrence.owner_id != self.owner_id:
            occurrence_trace(
                "validation_result", check="owner", outcome="failed",
                category="owner_mismatch",
            )
            return TaskExecutionResult(False, "failed", 0, 0, "owner_mismatch")
        if occurrence.status != "running":
            occurrence_trace(
                "validation_result", check="status", outcome="failed",
                category="occurrence_not_running", status=occurrence.status,
            )
            return TaskExecutionResult(False, occurrence.status, 0, 0, "occurrence_not_running")
        # The instant wait eligibility is judged against: the caller's
        # reference when it has one (the wake loop's own clock), otherwise the
        # process clock. A naive value is read as UTC, exactly as the
        # repository reads a naive stored instant.
        reference = now if isinstance(now, datetime) else datetime.now(timezone.utc)
        if reference.tzinfo is None or reference.utcoffset() is None:
            reference = reference.replace(tzinfo=timezone.utc)

        # Resolve the trusted destination for this task's actions.
        # For send_message tools, the chat_id comes from the task's
        # notification_destination (set at creation time from trusted
        # runtime context), never from the model.
        execution_context = self._fresh_context()
        # Trusted origin marker: this context belongs to a CLAIMED SCHEDULED
        # occurrence, not to an interactive owner request. It is written here
        # from runtime state (never from a model or a candidate) and is what
        # lets a tool tell the two apart — durable task creation is refused
        # from this context (see backend.ai.task_contract). The VALUE is the
        # occurrence's own durable key, not a bare boolean, so a consumer can
        # require a real scheduled-occurrence identity and prove it belongs to
        # the injected task id.
        occurrence_extra = dict(execution_context.extra) if execution_context.extra else {}
        occurrence_extra[SCHEDULED_OCCURRENCE_EXTRA] = occurrence.occurrence_key
        # The task id is runtime state, not a task argument: it lets an
        # owner-created History action load its own durable child row without
        # trusting anything the model or candidate supplied. Keep it scoped to
        # chains that actually carry that action; ordinary scheduled tools keep
        # exactly the context they had before.
        has_scheduled_history = any(
            isinstance(action, dict)
            and (action.get("name") or action.get("tool")) == SCHEDULED_HISTORY_ACTION
            for action in (occurrence.action_snapshot or [])
        )
        if has_scheduled_history:
            occurrence_extra[SCHEDULED_TASK_ID_EXTRA] = occurrence.task_id
        occurrence_trace(
            "provenance_injected",
            scheduled_history=has_scheduled_history,
            task_marker=has_scheduled_history,
            occurrence_marker=True,
        )
        task = await self.repository.get_task(self.owner_id, occurrence.task_id)
        if task is not None:
            dest = task.notification_destination or {}
            chat_id = dest.get("chat_id")
            if isinstance(chat_id, int) and chat_id != 0:
                occurrence_extra["chat_id"] = chat_id
        execution_context = ToolContext(
            telegram=execution_context.telegram,
            owner_id=execution_context.owner_id,
            tz_str=execution_context.tz_str,
            client=execution_context.client,
            extra=occurrence_extra,
        )

        actions = occurrence.action_snapshot
        if not isinstance(actions, list) or not actions or len(actions) > 5:
            occurrence_trace(
                "validation_result", check="action_snapshot", outcome="failed",
                category="invalid_action_snapshot",
            )
            return await self._fail(occurrence, "invalid_action_snapshot", 0, 0)
        calls: list[dict[str, Any]] = []
        execution_calls: list[dict[str, Any]] = []
        for action in actions:
            if not isinstance(action, dict):
                occurrence_trace(
                    "validation_result", check="action_snapshot", outcome="failed",
                    category="invalid_action",
                )
                return await self._fail(occurrence, "invalid_action", 0, 0)
            if CONDITION_KEY in action:
                # A condition declares no tool call: it is recorded under its own
                # reserved name — and never handed to the executor — so the chain's
                # per-action record stays position-complete. Its entire contract
                # is re-proved by ``resolve_conditions`` below, fail closed.
                calls.append({"name": CONDITION_TOOL, "arguments": {}})
                continue
            name = action.get("name") or action.get("tool")
            arguments = action.get("arguments", action.get("parameters", {}))
            if not isinstance(name, str) or not name or not isinstance(arguments, dict):
                occurrence_trace(
                    "validation_result", check="action_snapshot", outcome="failed",
                    category="invalid_action",
                )
                return await self._fail(occurrence, "invalid_action", 0, 0)
            if self.executor._registry.get(name) is None:
                occurrence_trace(
                    "validation_result", check="registered_action", outcome="failed",
                    category="unregistered_action", action=name,
                )
                return await self._fail(occurrence, "unregistered_action", 0, 0)
            calls.append({"name": name, "arguments": arguments})
        execution_calls = calls
        occurrence_trace(
            "actions_planned", count=len(calls),
            actions=",".join(str(call["name"]) for call in calls),
        )

        # AI-assisted occurrences: only tasks that persist an ai_instruction
        # pay for a provider round. Static tasks keep the exact deterministic
        # path with zero provider calls. The prepared calls still flow through
        # the SAME ToolExecutor below; the model is never an execution
        # authority and can never change the task's tool names.
        instruction = getattr(task, "ai_instruction", None) if task is not None else None
        generation_authorized = isinstance(instruction, str) and bool(instruction.strip())

        # Action-chain contract, re-proved BEFORE anything executes: a stored
        # reference that cannot resolve deterministically fails the whole
        # occurrence closed instead of running a partial chain with a guess.
        reference_error = action_reference_error(
            actions,
            self.executor._registry,
            generation_authorized=generation_authorized,
        )
        if reference_error:
            occurrence_trace(
                "validation_result", check="action_chain", outcome="failed",
                category="invalid_action_reference",
            )
            return await self._fail(
                occurrence, f"invalid_action_reference: {reference_error}", 0, 0
            )
        occurrence_trace("validation_result", check="action_chain", outcome="passed")

        # The bounded conditional structure, re-proved with the SAME rule
        # creation enforced: at most one condition, one contiguous run per
        # branch, the true run first, and a condition that reads a declared
        # output field of an EARLIER action of this same occurrence. A stored
        # chain that cannot be one fails closed BEFORE anything executes.
        layout, condition_error = resolve_conditions(
            actions,
            self.executor._registry,
            generation_authorized=generation_authorized,
        )
        if condition_error:
            occurrence_trace(
                "validation_result", check="condition_chain", outcome="failed",
                category="invalid_condition",
            )
            return await self._fail(
                occurrence, f"invalid_condition: {condition_error}", 0, 0
            )

        # Durable wait boundaries, re-proved with the SAME rule creation
        # enforced: a malformed timestamp, an absurdly distant instant or a
        # boundary that contradicts the chain's own order fails the whole
        # occurrence closed before any action runs — never a guessed wait.
        waits, _, wait_error = resolve_action_waits(
            actions,
            timezone_name=getattr(task, "timezone", None) or execution_context.tz_str,
            reference=reference,
        )
        if wait_error:
            occurrence_trace(
                "validation_result", check="wait_boundary", outcome="failed",
                category="invalid_wait_boundary",
            )
            return await self._fail(
                occurrence, f"invalid_wait_boundary: {wait_error}", 0, 0
            )
        # A RELATIVE wait (seconds) is re-proved with the same bound creation
        # enforced. Its absolute instant does not exist until the chain reaches
        # the action, so it is resolved once there and persisted with the park.
        relative_waits, relative_error = resolve_relative_waits(actions)
        if relative_error:
            occurrence_trace(
                "validation_result", check="relative_wait", outcome="failed",
                category="invalid_wait_boundary",
            )
            return await self._fail(
                occurrence, f"invalid_wait_boundary: {relative_error}", 0, 0
            )

        # The bounded question contract, re-proved with the SAME rule creation
        # enforced: bounded question arguments, no question inside a
        # conditional branch, and no wait boundary before the first question.
        # SEVERAL questions are allowed — the chain parks at each one, so at
        # most ONE is ever active. A stored chain that cannot satisfy the
        # rule fails closed BEFORE anything executes.
        question_error = question_chain_error(actions)
        if question_error:
            occurrence_trace(
                "validation_result", check="question_chain", outcome="failed",
                category="invalid_question",
            )
            return await self._fail(
                occurrence, f"invalid_question: {question_error}", 0, 0
            )

        # Durable per-action state: written as each action completes, read back
        # on a retry so a succeeded side effect is never repeated and a failed
        # action resumes where it stopped.
        prior_runs, record_error = _recorded_runs(occurrence)
        if record_error:
            occurrence_trace(
                "validation_result", check="action_record", outcome="failed",
                category="invalid_action_record",
            )
            return await self._fail(occurrence, record_error, 0, 0)
        mismatch = _run_record_mismatch(prior_runs, calls)
        if mismatch:
            occurrence_trace(
                "validation_result", check="action_record", outcome="failed",
                category="invalid_action_record",
            )
            return await self._fail(occurrence, mismatch, 0, 0)

        # A resumed question: the answer-consuming CAS already flipped this
        # occurrence to retry_pending and recorded the bounded answer + the
        # question run's ``succeeded`` result in the SAME durable write. Re-prove
        # that record here (the coordinator never trusts metadata it did not
        # just build): the pending-question record must be answered, carry the
        # bounded answer text, and the question run must be succeeded with the
        # SAME answer in its output. A record naming an action that is ALREADY
        # recorded ``succeeded`` in the durable run record is an EARLIER
        # checkpoint of a multi-question chain (the park write replaced it when
        # the chain reached the next question) — that record is stale and must
        # NOT gate this wake. Anything else fails closed instead of executing
        # the downstream chain with an unproven answer.
        resume_question = pending_question_from_metadata(occurrence.result_metadata)
        if resume_question is not None and resume_question.get("answered"):
            answered_position = resume_question.get("action")
            answered_run = next(
                (run for run in prior_runs if run["position"] == answered_position),
                None,
            )
            recorded_answer = (
                answered_run.get("output", {}).get(ANSWER_FIELD)
                if isinstance(answered_run, dict) and isinstance(answered_run.get("output"), dict)
                else None
            )
            already_proven = (
                answered_run is not None
                and answered_run.get("status") == "succeeded"
                and isinstance(recorded_answer, str)
                and bool(recorded_answer)
            )
            if not already_proven and answered_run is not None:
                return await self._fail(
                    occurrence, "answered_question_record_invalid", 0, 0
                )
            if already_proven:
                logger.info(
                    "TASK_CHAIN_ANSWER_RESUMED task_id=%s occurrence_key=%s action=%s",
                    occurrence.task_id, occurrence.occurrence_key,
                    answered_position,
                )

        # Execution-scoped provider attempt order: shared across this
        # occurrence's bounded preparation rounds and persisted with the
        # terminal outcome. A NEW execution starts empty, so it may use the
        # configured primary again (subject to the existing cooldowns).
        attempted_candidates: list[dict[str, Any]] = []
        routing_evidence: dict[str, Any] = {}
        if generation_authorized:
            try:
                prepared = self._prepared_from_metadata(occurrence, task)
                if prepared is not None:
                    calls = prepared  # durably prepared ahead of time — no provider call at the boundary
                    routing_evidence = self._stored_routing(occurrence)
                else:
                    prepared, routing_evidence = await self._prepare_calls(
                        calls, instruction, execution_context,
                        attempted_candidates=attempted_candidates,
                        routing=self._task_routing(occurrence, task),
                    )
                    self._validate_prepared_calls(calls, prepared)
                    calls = prepared
                # Deterministic content policy is re-proven AT the boundary for
                # every AI-assisted occurrence: the metadata path validated in
                # _prepared_from_metadata, this closes the occurrence-time path.
                self._enforce_content_policy(calls, instruction)
                # Presentation only: the validated calls stay intact for the
                # audit metadata below; the executor receives the visible form.
                execution_calls = present_calls(calls, instruction)
                if routing_evidence:
                    # Structured, content-free routing record (ids + outcomes).
                    logger.info(
                        "AI_TASK_ROUTING task_id=%s occurrence_key=%s configured=%s/%s "
                        "actual=%s/%s fallback=%s reason=%s attempts=%d",
                        occurrence.task_id, occurrence.occurrence_key,
                        routing_evidence.get("configured_provider", "-"),
                        routing_evidence.get("configured_model", "-"),
                        routing_evidence.get("actual_provider", "-"),
                        routing_evidence.get("actual_model", "-"),
                        routing_evidence.get("fallback_occurred", False),
                        routing_evidence.get("fallback_reason", "-") or "-",
                        len(routing_evidence.get("attempts") or []),
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return await self.handle_failure(occurrence, exc, action_count=len(calls))

        # The live per-action state of THIS attempt: seeded from the durable
        # record, updated as each action completes, and readable by the failure
        # path even when the chain is cut short by a timeout or an exception.
        state: dict[int, dict[str, Any]] = {run["position"]: run for run in prior_runs}
        started = time.perf_counter()
        execution_timeout = (
            MAX_SCHEDULED_HISTORY_EXECUTION_SECONDS
            if has_scheduled_history else MAX_EXECUTION_SECONDS
        )
        occurrence_trace(
            "execution_started", action_count=len(calls),
            timeout_s=execution_timeout,
        )
        try:
            outcome = await asyncio.wait_for(
                self._execute_chain(
                    occurrence, calls, execution_calls, state, execution_context,
                    waits, reference, relative_waits, layout,
                ),
                timeout=execution_timeout,
            )
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError as exc:
            occurrence_trace(
                "execution_timeout", timeout_s=execution_timeout,
                category="execution_timeout",
            )
            unknown = self._unknown_side_effect_position(state, calls)
            if unknown is not None:
                return await self._fail(
                    occurrence, "action_side_effect_uncertain",
                    _succeeded_count(state), len(calls),
                    runs=_ordered_runs(state),
                )
            return await self.handle_failure(
                occurrence, exc, action_count=len(calls),
                runs=_ordered_runs(state) or None,
            )
        except Exception as exc:
            occurrence_trace(
                "execution_failed", exception=type(exc).__name__,
                category="execution_exception",
            )
            unknown = self._unknown_side_effect_position(state, calls)
            if unknown is not None:
                return await self._fail(
                    occurrence, "action_side_effect_uncertain",
                    _succeeded_count(state), len(calls),
                    runs=_ordered_runs(state),
                )
            return await self.handle_failure(
                occurrence, exc, action_count=len(calls),
                runs=_ordered_runs(state) or None,
            )

        if outcome.paused_at is not None:
            return await self._park_at_wait(occurrence, outcome, calls, started)
        if outcome.asked_at is not None:
            return await self._park_at_question(occurrence, outcome, calls, started)
        if outcome.uncertain_at is not None:
            # The side effect may have happened and its result is not durable.
            # Terminal and explicitly uncertain: never retried.
            occurrence_trace(
                "terminal_outcome", outcome="uncertain",
                action=outcome.uncertain_at,
            )
            return await self._fail(
                occurrence, "action_side_effect_uncertain",
                outcome.succeeded, len(calls), runs=outcome.runs,
            )

        successful = outcome.succeeded
        duration_ms = round((time.perf_counter() - started) * 1000, 1)
        routing_attempts = _compact_provider_attempts(attempted_candidates)
        metadata = _bounded_metadata({
            "action_count": len(calls),
            "successful_action_count": successful,
            "duration_ms": duration_ms,
            "terminal_status": "succeeded" if outcome.failed_position is None else "failed",
            "actions": outcome.runs,
            **({"provider_attempts": routing_attempts} if routing_attempts else {}),
            **self._routing_metadata(routing_evidence),
        })
        if outcome.failed_position is not None:
            return await self.handle_failure(
                occurrence,
                outcome.failure,
                successful=successful,
                action_count=len(calls),
                metadata=metadata,
                runs=outcome.runs,
            )
        updated = await self.repository.transition_occurrence(
            self.owner_id, occurrence.task_id, occurrence.occurrence_key,
            "succeeded", current=occurrence, result_metadata=metadata,
            **self._preparation_updates(task, calls),
        )
        if updated is None:
            occurrence_trace(
                "terminal_outcome", outcome="unknown",
                category="state_persist_failed",
            )
            return TaskExecutionResult(False, "unknown", len(calls), successful, "state_persist_failed", metadata)
        occurrence_trace(
            "terminal_outcome", outcome="succeeded",
            successful_actions=successful, action_count=len(calls),
            duration_ms=duration_ms,
        )
        await self._deliver_result(task, outcome.results, execution_context, occurrence.occurrence_key)
        return TaskExecutionResult(True, "succeeded", len(calls), successful, metadata=metadata)

    def _unknown_side_effect_position(
        self, state: dict[int, dict[str, Any]], calls: list[dict[str, Any]]
    ) -> int | None:
        """The position whose side effect may have happened but is unrecorded.

        An ``uncertain`` record always qualifies. A ``running`` record
        qualifies only when its tool declares itself non-idempotent: for any
        other action a retry is safe and stays allowed. This is the guard that
        keeps an interrupted send from being repeated after a timeout or a
        crash.
        """
        for position, run in sorted(state.items()):
            if not isinstance(run, dict):
                continue
            if run.get("status") == "uncertain":
                return position
            if run.get("status") != "running":
                continue
            if position < 1 or position > len(calls):
                return position
            tool = self.executor._registry.get(calls[position - 1]["name"])
            if tool is not None and declared_non_idempotent(tool):
                return position
        return None

    @staticmethod
    def _answered_question_position(
        state: dict[int, dict[str, Any]]
    ) -> int | None:
        """The LAST question position this chain already consumed.

        The highest question-tool run recorded ``succeeded`` with the bounded
        answer in its output — the checkpoint whose park tail may have been
        labelled ``skipped`` and which a resumed wake must re-open.
        """
        answered = [
            run["position"]
            for run in state.values()
            if isinstance(run, dict)
            and run.get("tool") == QUESTION_TOOL
            and run.get("status") == "succeeded"
            and isinstance(run.get("output"), dict)
            and ANSWER_FIELD in run["output"]
        ]
        return max(answered) if answered else None

    async def _execute_chain(
        self,
        occurrence: OccurrenceRecord,
        calls: list[dict[str, Any]],
        execution_calls: list[dict[str, Any]],
        state: dict[int, dict[str, Any]],
        execution_context: ToolContext,
        waits: list[datetime | None],
        reference: datetime,
        relative_waits: list[int | None] | None = None,
        layout: BranchLayout | None = None,
    ) -> _ChainOutcome:
        """Run ONE occurrence's ordered actions as a durable chain.

        Sequential by construction: action N+1 is not even resolved until
        action N has SUCCEEDED, so a failure stops the chain (later actions
        are recorded ``pending`` and never run). Each action's call still
        goes through the single ToolExecutor (never ``tool.execute()``
        directly), its arguments may reference a declared output field of an
        EARLIER action of this same occurrence (resolved here,
        deterministically), and its bounded result/state is persisted through
        the occurrence's own metadata before the next action starts. An
        action already recorded ``succeeded`` in an earlier attempt is NOT
        re-executed: its recorded output stays available to later references.
        An action whose durable wait boundary has not arrived stops the walk
        BEFORE it is marked running or executed (it stays ``pending``), and
        the occurrence parks on that instant until the wake loop serves it
        again.

        When the chain carries the ONE bounded condition (``layout``), exactly
        one of its two labelled branches runs: the condition is evaluated from
        the recorded results of earlier actions and its selection is persisted
        BEFORE the branch starts, so a restart resumes the SAME branch, the
        condition is never re-evaluated, and the other branch's actions are
        recorded ``skipped`` without ever running. Gating happens BEFORE the
        wait check, so an unselected action can never park the chain.
        """
        registry = self.executor._registry
        results: list[ToolExecutionResult] = []
        skipped = 0
        not_selected = 0
        failed_position: int | None = None
        failure: Any = ""
        paused_at: int | None = None
        paused_until: datetime | None = None
        asked_at: int | None = None
        question_record: dict[str, Any] | None = None
        uncertain_at: int | None = None
        if layout is not None and any(
            run.get("status") == BRANCH_SKIPPED_STATUS for run in state.values()
        ):
            # A conditional chain that PARKED on a question after its branch
            # selection: the park tail labelled the rest of the SELECTED run
            # ``skipped`` (the walk had stopped at the open question). If that
            # question has since been answered, those labels described the
            # interrupted wait — not a branch the condition rejected — and
            # the resumed walk must run them in order. The non-selected
            # branch keeps its skip (it is on the other side of the durable
            # selection, which survived the park in the run record).
            selected = selected_branch_from_runs(
                _ordered_runs(state), layout.condition_position
            )[0]
            answered_position = self._answered_question_position(state)
            if selected is not None:
                for position, call in enumerate(calls, start=1):
                    run = state.get(position)
                    if (
                        isinstance(run, dict)
                        and run.get("status") == BRANCH_SKIPPED_STATUS
                        and layout.branches.get(position) == selected
                        and (answered_position is None or position > answered_position)
                    ):
                        state[position] = build_action_run(
                            position, call["name"], "pending"
                        )
        for position, call in enumerate(calls, start=1):
            name = call["name"]
            recorded = state.get(position)
            if (
                recorded is None
                and name == QUESTION_TOOL
                and any(
                    run.get("position") == position
                    and run.get("tool") == QUESTION_TOOL
                    and run.get("status") == "succeeded"
                    for run in state.values()
                )
            ):
                # Impossible in production (a succeeded question run makes the
                # walk skip this position), but if the durable record ever
                # disagreed with itself, refusing beats re-asking the owner.
                failed_position, failure = position, "question_record_conflict"
                break
            if recorded is not None and recorded["status"] == "succeeded":
                skipped += 1
                occurrence_trace(
                    "action_result", position=position, action=name,
                    outcome="already_succeeded",
                )
                continue
            if recorded is not None and recorded["status"] == BRANCH_SKIPPED_STATUS:
                # Durable proof that this action belongs to the branch this
                # occurrence never selected: nothing to re-derive, never run.
                not_selected += 1
                occurrence_trace(
                    "action_result", position=position, action=name,
                    outcome="branch_not_selected",
                )
                continue
            if recorded is not None and recorded["status"] == "uncertain":
                # A previous attempt proved the side effect MAY have happened
                # but could not record the result. It is never repeated.
                failed_position, failure = position, "action_side_effect_uncertain"
                uncertain_at = position
                break
            if recorded is not None and recorded["status"] == "running":
                # The previous attempt entered this action and stopped before
                # recording an outcome. For an action that could duplicate a
                # real side effect, that is unknown — never retried blindly.
                tool = registry.get(name)
                if tool is not None and declared_non_idempotent(tool):
                    state[position] = build_action_run(
                        position, name, "uncertain",
                        error="action_outcome_unknown",
                        wait_until=recorded.get("wait_until"),
                    )
                    failed_position, failure = position, "action_side_effect_uncertain"
                    uncertain_at = position
                    break
            if layout is not None and position == layout.condition_position:
                # The ONE conditional decision of this occurrence: its source is
                # an EARLIER action's recorded result, it is never a tool call of
                # its own, and it selects exactly one branch. A condition that
                # cannot be decided fails the occurrence closed WITHOUT choosing
                # a branch, so neither branch runs.
                matched, condition_reason = evaluate_condition(
                    layout.condition, _ordered_runs(state)
                )
                if condition_reason:
                    state[position] = build_action_run(
                        position, name, "failed", error=condition_reason
                    )
                    failed_position, failure = position, condition_reason
                    break
                state[position] = build_action_run(
                    position, name, "succeeded", output=condition_run_output(matched)
                )
                occurrence_trace(
                    "action_result", position=position, action=name,
                    outcome="condition_evaluated", selected_branch=branch_name(matched),
                )
                # The SELECTION becomes durable BEFORE either branch runs: a
                # crash after this write resumes the SAME branch and can never
                # re-evaluate the condition or start the other branch.
                await self._persist_runs(occurrence, state)
                logger.info(
                    "TASK_CONDITION_EVALUATED task_id=%s occurrence_key=%s action=%s "
                    "matched=%s selected_branch=%s already_succeeded=%s",
                    occurrence.task_id, occurrence.occurrence_key, position,
                    matched, branch_name(matched), skipped,
                )
                continue
            if layout is not None and layout.branches.get(position) is not None:
                selected, selection_reason = selected_branch_from_runs(
                    _ordered_runs(state), layout.condition_position
                )
                if selection_reason:
                    state[position] = build_action_run(
                        position, name, "failed", error=selection_reason
                    )
                    failed_position, failure = position, selection_reason
                    break
                if layout.branches[position] != selected:
                    # The non-selected branch is permanently inactive for this
                    # occurrence — including across restarts.
                    state[position] = build_action_run(
                        position, name, BRANCH_SKIPPED_STATUS
                    )
                    not_selected += 1
                    occurrence_trace(
                        "action_result", position=position, action=name,
                        outcome="branch_not_selected",
                    )
                    continue
            boundary = waits[position - 1] if position - 1 < len(waits) else None
            seconds = (
                relative_waits[position - 1]
                if relative_waits is not None and position - 1 < len(relative_waits)
                else None
            )
            if boundary is None and seconds is not None:
                # Resolve a RELATIVE wait EXACTLY once: the absolute instant is
                # taken from this occurrence's own durable record when a
                # previous attempt already resolved it, so a restart resumes
                # the remainder of the SAME wait instead of waiting again.
                recorded_wait = recorded.get("wait_until") if isinstance(recorded, dict) else None
                persisted = _parse_wait_instant(recorded_wait)
                if persisted is not None:
                    boundary = persisted
                else:
                    # A relative wait starts NOW — when the chain reached this
                    # action, after every earlier action completed — not at the
                    # occurrence's start/wake instant. A slow send must not
                    # shorten the two minutes that follow it.
                    reached_at = self._clock()
                    if not isinstance(reached_at, datetime):
                        reached_at = datetime.now(timezone.utc)
                    elif reached_at.tzinfo is None:
                        reached_at = reached_at.replace(tzinfo=timezone.utc)
                    boundary = reached_at + timedelta(seconds=seconds)
                wait_text = boundary.isoformat()
                if not isinstance(recorded, dict) or recorded.get("wait_until") != wait_text:
                    state[position] = build_action_run(
                        position, name, "pending", wait_until=wait_text
                    )
                    if len(calls) > 1:
                        await self._persist_runs(occurrence, state)
            if boundary is not None and reference < boundary:
                paused_at, paused_until = position, boundary
                occurrence_trace(
                    "action_wait", position=position, action=name,
                    outcome="parked", not_before=boundary.isoformat(),
                )
                break
            if name == QUESTION_TOOL:
                arguments = execution_calls[position - 1].get("arguments", {})
                resolved, reason = resolve_action_arguments(arguments, _ordered_runs(state))
                if reason:
                    state[position] = build_action_run(position, name, "failed", error=reason)
                    failed_position, failure = position, reason
                    break
                # The ONE question of this occurrence: SEND it through the
                # executor (the registered tool, the real Telegram boundary),
                # then stop the walk. The action's durable run record stays
                # ``pending`` — QUESTION WAITING is never QUESTION RUNNING and
                # never QUESTION SUCCESS — and the occurrence parks on
                # ``waiting_answer`` with the question's durable correlation
                # identity (chat + message id of the SENT message) until the
                # owner's correlated reply consumes it.
                state[position] = build_action_run(position, name, "pending")
                await self._persist_runs(occurrence, state)
                occurrence_trace(
                    "action_started", position=position, action=name,
                    action_kind="question",
                )
                result = (await self.executor.execute_calls(
                    [{"name": name, "arguments": resolved}],
                    owner_id=self.owner_id,
                    session_id=f"task:{occurrence.task_id}:{occurrence.occurrence_key}",
                    context_override=execution_context,
                ))[0]
                results.append(result)
                occurrence_trace(
                    "action_result", position=position, action=name,
                    outcome="succeeded" if result.success else "failed",
                )
                if not result.success:
                    # Existing action failure semantics: the question was NOT
                    # asked, nothing is answered, nothing is parked — the
                    # ordinary retry/failure contract applies.
                    failure = self._action_failure(result)
                    state[position] = build_action_run(
                        position, name, "failed", error=str(failure)
                    )
                    failed_position, failure = position, failure
                    break
                sent_chat = result.data.get(QUESTION_CHAT_ID_KEY)
                sent_message = result.data.get(QUESTION_MESSAGE_ID_KEY)
                try:
                    question_record = build_pending_question(
                        action=position,
                        chat_id=sent_chat,
                        message_id=sent_message,
                        question_text=result.data.get(QUESTION_TEXT_KEY) or arguments.get("question"),
                        asked_at=datetime.now(timezone.utc).isoformat(),
                    )
                except (TaskContractError, TypeError, ValueError) as exc:
                    state[position] = build_action_run(
                        position, name, "failed", error=f"question_identity_unavailable: {exc}"
                    )
                    failed_position, failure = position, (
                        f"question_identity_unavailable: {exc}"
                    )
                    break
                asked_at = position
                # A conditional chain parking on a BRANCH question: the other
                # branch's actions can never run for this occurrence, so they
                # are marked ``skipped`` in the SAME durable write the park
                # carries (3C's inactive-branch rule, applied at the park).
                if layout is not None:
                    selected, _err = selected_branch_from_runs(
                        _ordered_runs(state), layout.condition_position
                    )
                    if selected is not None:
                        for later, later_call in enumerate(calls, start=1):
                            if later <= position:
                                continue
                            recorded_later = state.get(later)
                            if (
                                isinstance(recorded_later, dict)
                                and recorded_later.get("status") == "succeeded"
                            ):
                                continue
                            if layout.branches.get(later) not in (None, selected):
                                state[later] = build_action_run(
                                    later, later_call["name"], BRANCH_SKIPPED_STATUS
                                )
                                not_selected += 1
                break
            arguments = execution_calls[position - 1].get("arguments", {})
            resolved, reason = resolve_action_arguments(arguments, _ordered_runs(state))
            if reason:
                state[position] = build_action_run(position, name, "failed", error=reason)
                failed_position, failure = position, reason
                break
            state[position] = build_action_run(
                position, name, "running",
                wait_until=boundary.isoformat() if boundary is not None else None,
            )
            # A single-action chain has no prior side effect to fence: its
            # terminal write carries the complete run record, and the durable
            # claim already says "running". Writing the per-action record here
            # (and again after success) would add four requests (two reads and
            # two writes) per occurrence without changing any recovery decision. Longer
            # chains keep every per-action write — that is what stops a retry
            # from replaying an action that already succeeded.
            if len(calls) > 1:
                await self._persist_runs(occurrence, state)
            occurrence_trace("action_started", position=position, action=name)
            result = (await self.executor.execute_calls(
                [{"name": name, "arguments": resolved}],
                owner_id=self.owner_id,
                session_id=f"task:{occurrence.task_id}:{occurrence.occurrence_key}",
                context_override=execution_context,
            ))[0]
            results.append(result)
            occurrence_trace(
                "action_result", position=position, action=name,
                outcome="succeeded" if result.success else "failed",
                error_category="tool_failure" if not result.success else "-",
            )
            if not result.success:
                tool = registry.get(name)
                executor_timeout = (
                    str(result.error or "").strip().lower() == "timeout"
                    or "timed out" in str(result.message or "").lower()
                )
                if (
                    executor_timeout
                    and tool is not None
                    and declared_non_idempotent(tool)
                ):
                    # The executor's own deadline cancelled a send. Whether the
                    # message left the process is unknown — never retry it.
                    state[position] = build_action_run(
                        position, name, "uncertain",
                        error="tool_delivery_unknown",
                        wait_until=boundary.isoformat() if boundary is not None else None,
                    )
                    failed_position, failure = position, "action_side_effect_uncertain"
                    uncertain_at = position
                    break
                if isinstance(result.data, dict) and result.data.get("uncertain"):
                    # The tool could not prove whether its Telegram side effect
                    # happened (e.g. a send timeout). Never retry it blindly.
                    state[position] = build_action_run(
                        position, name, "uncertain",
                        error="tool_delivery_unknown",
                        wait_until=boundary.isoformat() if boundary is not None else None,
                    )
                    failed_position, failure = position, "action_side_effect_uncertain"
                    uncertain_at = position
                    break
                failure = self._action_failure(result)
                state[position] = build_action_run(
                    position, name, "failed", error=str(failure),
                    wait_until=boundary.isoformat() if boundary is not None else None,
                )
                failed_position = position
                break
            tool = registry.get(name)
            state[position] = build_action_run(
                position, name, "succeeded",
                output=bounded_action_output(
                    result.data,
                    declared_consumable_output_fields(tool) if tool is not None else (),
                ),
                wait_until=boundary.isoformat() if boundary is not None else None,
            )
            if len(calls) > 1:
                persisted = await self._persist_runs(occurrence, state)
                if not persisted and tool is not None and declared_non_idempotent(tool):
                    # The side effect happened, but its result is not durable.
                    # Stop here: a retry could send the message a second time.
                    state[position] = build_action_run(
                        position, name, "uncertain",
                        error="action_result_persist_failed",
                        wait_until=boundary.isoformat() if boundary is not None else None,
                    )
                    failed_position, failure = position, "action_side_effect_uncertain"
                    uncertain_at = position
                    break
        # Actions the chain never reached are recorded explicitly pending, so
        # the occurrence always carries the full per-action state — except the
        # branch the condition did NOT select, which is recorded ``skipped`` at
        # every durable write: it is permanently inactive for this occurrence
        # and must never read as "still to run", not even while the selected
        # branch is parked on a wait boundary or stopped by a failure.
        selected_branch: str | None = None
        if layout is not None:
            selected_branch, _selection_error = selected_branch_from_runs(
                _ordered_runs(state), layout.condition_position
            )
        for position, call in enumerate(calls, start=1):
            if position in state:
                continue
            label = layout.branches.get(position) if layout is not None else None
            if label is not None and selected_branch is not None and label != selected_branch:
                state[position] = build_action_run(
                    position, call["name"], BRANCH_SKIPPED_STATUS
                )
                not_selected += 1
                continue
            state[position] = build_action_run(position, call["name"], "pending")
        if skipped:
            logger.info(
                "TASK_CHAIN_RESUMED task_id=%s occurrence_key=%s attempt=%s "
                "already_succeeded=%s not_selected=%s executed=%s",
                occurrence.task_id, occurrence.occurrence_key, occurrence.attempt,
                skipped, not_selected, len(results),
            )
        if paused_at is not None:
            logger.info(
                "TASK_CHAIN_PAUSED task_id=%s occurrence_key=%s action=%s "
                "not_before=%s already_succeeded=%s not_selected=%s",
                occurrence.task_id, occurrence.occurrence_key, paused_at,
                paused_until.isoformat() if paused_until else "-", skipped,
                not_selected,
            )
        return _ChainOutcome(
            results=results,
            runs=_ordered_runs(state),
            failed_position=failed_position,
            failure=failure,
            skipped=skipped,
            paused_at=paused_at,
            paused_until=paused_until,
            not_selected=not_selected,
            asked_at=asked_at,
            question_record=question_record,
            uncertain_at=uncertain_at,
        )

    async def _park_at_wait(
        self,
        occurrence: OccurrenceRecord,
        outcome: _ChainOutcome,
        calls: list[dict[str, Any]],
        started: float,
    ) -> TaskExecutionResult:
        """Persist a reached wait boundary and stop THIS attempt honestly.

        The occurrence parks on the boundary as the existing durable
        eligibility instant (``retry_pending`` + ``retry_at``): the one
        non-terminal state the schema constraint allows, the claim CAS
        accepts, the wake loop already polls (``list_due_retry_occurrences``,
        generically, without knowing why), and recovery leaves alone — so a
        waiting boundary can never be mistaken for a running action and
        never becomes ``restart_side_effect_uncertain``. The attempt count is
        untouched: a wait is not a failure. The bounded per-action record is
        written to BOTH metadata channels, because the resume reader consults
        ``error_metadata`` first (failures were the only mid-chain durable
        write before waits existed) and a stale record there could replay an
        action that already succeeded.
        """
        boundary = outcome.paused_until
        if boundary is None or outcome.paused_at is None:
            return TaskExecutionResult(
                False, "unknown", len(calls), outcome.succeeded, "wait_boundary_missing"
            )
        successful = outcome.succeeded
        try:
            record = _bounded_metadata({
                "action_count": len(calls),
                "successful_action_count": successful,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                "waiting_action": outcome.paused_at,
                "waiting_until": boundary.isoformat(),
                ACTION_RUNS_KEY: outcome.runs,
            })
        except ValueError as exc:
            logger.warning(
                "TASK_CHAIN_WAIT_RECORD_INVALID task_id=%s occurrence_key=%s exception=%s",
                occurrence.task_id, occurrence.occurrence_key, type(exc).__name__,
            )
            return TaskExecutionResult(
                False, "unknown", len(calls), successful, "wait_persist_failed"
            )
        try:
            parked = await self.repository.transition_occurrence(
                self.owner_id, occurrence.task_id, occurrence.occurrence_key,
                "retry_pending", current=occurrence, retry_at=boundary,
                result_metadata=record, error_metadata=record,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            occurrence_trace(
                "terminal_outcome", outcome="unknown",
                category="wait_persist_failed", exception=type(exc).__name__,
            )
            logger.warning(
                "TASK_CHAIN_WAIT_PERSIST_FAILED task_id=%s occurrence_key=%s "
                "exception=%s",
                occurrence.task_id, occurrence.occurrence_key, type(exc).__name__,
            )
            parked = None
        if parked is None:
            # The wait was NOT durably persisted: report it truthfully instead
            # of claiming the occurrence is parked (it is still `running`, so
            # recovery will resolve it under its own contract).
            return TaskExecutionResult(
                False, "unknown", len(calls), successful, "wait_persist_failed", record
            )
        occurrence_trace(
            "terminal_outcome", outcome="waiting",
            waiting_action=outcome.paused_at,
            not_before=boundary.isoformat(),
        )
        return TaskExecutionResult(False, "waiting", len(calls), successful, metadata=record)

    async def _park_at_question(
        self,
        occurrence: OccurrenceRecord,
        outcome: _ChainOutcome,
        calls: list[dict[str, Any]],
        started: float,
    ) -> TaskExecutionResult:
        """Persist the sent question and park THIS occurrence on the answer.

        The occurrence parks on ``waiting_answer`` — the ONE non-terminal
        status that is neither a retry nor a running action: the wake loop,
        the retry query, recovery and the claim CAS never consume it, and the
        attempt count is untouched (a question is not a failure). The bounded
        pending-question record (action position, question message chat/id,
        bounded text, asked-at) rides BOTH metadata channels exactly like a
        wait-park record, together with the per-action run record whose
        question entry stays ``pending`` — QUESTION WAITING is never QUESTION
        SUCCESS. The downstream actions are re-listed ``pending``, so the
        parked row always carries the complete per-action state.

        If the park itself fails to persist, the question HAS been sent but
        is NOT durably recorded: the outcome is reported honestly as
        ``question_park_failed`` (the row is still ``running`` and recovery
        resolves it under its own contract) — never as a success, and the
        owner may re-answer; the resume CAS refuses anything that is not the
        parked row, so no answer can be consumed twice.
        """
        position = outcome.asked_at
        record_payload = outcome.question_record
        if position is None or not isinstance(record_payload, dict):
            return TaskExecutionResult(
                False, "unknown", len(calls), outcome.succeeded, "question_record_missing"
            )
        successful = outcome.succeeded
        # A multi-question chain re-enters _execute_chain after each answer:
        # when the walk reaches the question position whose run is ALREADY
        # recorded ``succeeded`` (the answer's own run record), the walk never
        # stops there (skipped), so an asked_at outcome can only be a LATER
        # question. An answered_at outcome naming an already-succeeded run
        # would mean a re-send of a question this occurrence already consumed
        # — refused here as a durable no-op instead of re-parking.
        prior_at_position = next(
            (
                run for run in outcome.runs
                if run.get("position") == position
            ),
            None,
        )
        if (
            isinstance(prior_at_position, dict)
            and prior_at_position.get("status") == "succeeded"
            and prior_at_position.get("tool") == QUESTION_TOOL
        ):
            logger.warning(
                "TASK_CHAIN_QUESTION_RESEND_REFUSED task_id=%s occurrence_key=%s "
                "action=%s",
                occurrence.task_id, occurrence.occurrence_key, position,
            )
            return TaskExecutionResult(
                False, "unknown", len(calls), successful, "question_resend_refused"
            )
        try:
            record = _bounded_metadata({
                "action_count": len(calls),
                "successful_action_count": successful,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                "asking_action": position,
                PENDING_QUESTION_KEY: record_payload,
                ACTION_RUNS_KEY: outcome.runs,
            })
        except ValueError as exc:
            logger.warning(
                "TASK_CHAIN_QUESTION_RECORD_INVALID task_id=%s occurrence_key=%s exception=%s",
                occurrence.task_id, occurrence.occurrence_key, type(exc).__name__,
            )
            return TaskExecutionResult(
                False, "unknown", len(calls), successful, "question_persist_failed"
            )
        try:
            parked = await self.repository.transition_occurrence(
                self.owner_id, occurrence.task_id, occurrence.occurrence_key,
                WAITING_ANSWER_STATUS, current=occurrence,
                result_metadata=record, error_metadata=record,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            occurrence_trace(
                "terminal_outcome", outcome="unknown",
                category="question_park_failed", exception=type(exc).__name__,
            )
            logger.warning(
                "TASK_CHAIN_QUESTION_PERSIST_FAILED task_id=%s occurrence_key=%s "
                "exception=%s",
                occurrence.task_id, occurrence.occurrence_key, type(exc).__name__,
            )
            parked = None
        if parked is None:
            return TaskExecutionResult(
                False, "unknown", len(calls), successful, "question_park_failed", record
            )
        occurrence_trace(
            "terminal_outcome", outcome="waiting_answer",
            asking_action=position,
        )
        logger.info(
            "TASK_CHAIN_WAITING_ANSWER task_id=%s occurrence_key=%s action=%s "
            "question_message=%s:%s already_succeeded=%s",
            occurrence.task_id, occurrence.occurrence_key, position,
            record_payload.get(QUESTION_CHAT_ID_KEY),
            record_payload.get(QUESTION_MESSAGE_ID_KEY), successful,
        )
        return TaskExecutionResult(False, WAITING_ANSWER_STATUS, len(calls), successful, metadata=record)

    @staticmethod
    def _action_failure(result: ToolExecutionResult) -> str | BaseException:
        """The failure reason of ONE action, classified as before.

        A timeout keeps its retryable classification; every other tool failure
        keeps the existing deterministic (non-retryable) outcome.
        """
        failure: str | BaseException = result.error or result.message or "action_failed"
        if failure == "timeout" or str(result.message or "").lower().startswith("timeout"):
            return TimeoutError(result.message or "tool timed out")
        return failure

    async def _persist_runs(
        self, occurrence: OccurrenceRecord, state: dict[int, dict[str, Any]]
    ) -> bool:
        """Persist the bounded per-action record while the chain runs.

        Written on the occurrence's OWN bounded metadata (no schema change) so
        a restart or retry can never replay a side effect the record already
        accounts for. Returns whether the write was durable: a lost write is
        logged, never reported as success, and a caller whose action is
        non-idempotent stops instead of continuing on an unrecorded effect.
        """
        try:
            updated = await self.repository.transition_occurrence(
                self.owner_id, occurrence.task_id, occurrence.occurrence_key,
                "running", current=occurrence, result_metadata=_bounded_metadata({
                    ACTION_RUNS_KEY: _ordered_runs(state),
                }),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "TASK_ACTION_RECORD_PERSIST_FAILED task_id=%s occurrence_key=%s exception=%s",
                occurrence.task_id, occurrence.occurrence_key, type(exc).__name__,
            )
            return False
        if updated is None:
            logger.warning(
                "TASK_ACTION_RECORD_PERSIST_SKIPPED task_id=%s occurrence_key=%s status=%s",
                occurrence.task_id, occurrence.occurrence_key, occurrence.status,
            )
            return False
        return True

    async def prepare_ahead(self, occurrence: OccurrenceRecord) -> list[dict[str, Any]] | None:
        """Prepare AI arguments BEFORE the occurrence is due (no side effects).

        Runs the bounded AI preparation for an AI-assisted occurrence and
        persists the validated result as a version-stamped ``PreparedAction``
        in the occurrence's existing ``preparation_metadata`` column (no
        schema change). Pure preparation: this method NEVER executes a tool
        and NEVER touches Telegram — the ToolExecutor below remains the only
        execution authority, and only at the occurrence boundary.

        Returns the prepared calls, or ``None`` when preparation is not
        applicable (static task), already durably prepared, or failed (the
        failure is logged; execution will then fall back to the documented
        occurrence-time preparation path).
        """
        if occurrence.owner_id != self.owner_id:
            return None
        task = await self.repository.get_task(self.owner_id, occurrence.task_id)
        if task is None:
            return None
        instruction = getattr(task, "ai_instruction", None)
        if not isinstance(instruction, str) or not instruction.strip():
            return None  # static task — nothing to prepare
        if self._prepared_from_metadata(occurrence, task) is not None:
            return None  # already durably prepared for this occurrence
        actions = occurrence.action_snapshot
        if not isinstance(actions, list) or not actions or len(actions) > 5:
            return None
        if len(actions) != 1:
            # The metadata column stores exactly ONE PreparedAction. A
            # multi-action occurrence's ahead-of-time provider round could
            # never be persisted, so paying for it would be pure waste; it
            # keeps occurrence-time preparation at its boundary instead.
            return None
        templates = []
        for action in actions:
            if not isinstance(action, dict):
                return None
            name = action.get("name") or action.get("tool")
            arguments = action.get("arguments", action.get("parameters", {}))
            if not isinstance(name, str) or not name or not isinstance(arguments, dict):
                return None
            templates.append({"name": name, "arguments": arguments})
        try:
            prepared, evidence = await self._prepare_calls(
                templates, instruction, routing=self._task_routing(occurrence, task)
            )
            self._validate_prepared_calls(templates, prepared)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "TASK_PREPARE_AHEAD_FAILED task_id=%s occurrence_key=%s exception=%s "
                "category=%s stage=%s attempts=%s violation=%s detail=%s",
                occurrence.task_id, occurrence.occurrence_key, type(exc).__name__,
                getattr(exc, "category", ""), getattr(exc, "stage", ""),
                getattr(exc, "attempts", ""), getattr(exc, "policy_violation", "") or "-",
                str(exc)[:200],
            )
            return None
        prepared_at = datetime.now(timezone.utc).isoformat()
        if len(prepared) != 1:
            # The metadata column holds exactly ONE PreparedAction; multi-action
            # AI tasks keep execution-time preparation (existing behavior).
            return prepared
        try:
            metadata = PreparedAction(
                definition_version=int(getattr(task, "version", 1) or 1),
                action=prepared[0],
                prepared_at=prepared_at,
            ).as_dict()
        except (TaskContractError, TypeError, ValueError):
            return prepared  # metadata contract rejected it; execution still prepares then
        # The routing decision travels WITH the prepared action under the
        # mutable result_metadata (never the immutable top-level model_routing
        # snapshot): the boundary cannot re-derive which model answered ahead
        # of time, so its execution record carries this bounded record.
        existing_metadata = (
            dict(occurrence.result_metadata)
            if isinstance(getattr(occurrence, "result_metadata", None), dict)
            else {}
        )
        updates: dict[str, Any] = {"preparation_metadata": metadata}
        routing_update = self._routing_metadata(evidence)
        if routing_update:
            try:
                updates["result_metadata"] = _bounded_metadata({
                    **existing_metadata, **routing_update,
                })
            except (TypeError, ValueError):
                return prepared  # oversized metadata; keep occurrence-time path
        try:
            await self.repository.transition_occurrence(
                self.owner_id, occurrence.task_id, occurrence.occurrence_key,
                occurrence.status if occurrence.status in {"claimed", "retry_pending", "interrupted"} else "claimed",
                **updates,
            )
        except (ValueError, TypeError):
            return prepared  # persistence failed; execution still prepares then
        logger.info(
            "TASK_PREPARED_AHEAD task_id=%s occurrence_key=%s scheduled_for=%s prepared_at=%s",
            occurrence.task_id, occurrence.occurrence_key,
            occurrence.scheduled_for.isoformat() if occurrence.scheduled_for else "-", prepared_at,
        )
        return prepared

    def _prepared_from_metadata(
        self, occurrence: OccurrenceRecord, task: Any
    ) -> list[dict[str, Any]] | None:
        """Return a durably persisted, still-valid prepared action, or None.

        Validity is re-proven from the persisted record: correct kind, SAME
        definition version, tool name identical to the occurrence's stored
        action snapshot, contract-valid arguments, and content that still
        satisfies the deterministic policy. Anything stale or invalid is
        ignored — never executed blindly (restart safety).
        """
        metadata = occurrence.preparation_metadata or {}
        if not isinstance(metadata, dict) or not metadata:
            return None
        instruction = getattr(task, "ai_instruction", None)
        if not isinstance(instruction, str) or not instruction.strip():
            return None
        try:
            if metadata.get("kind") != "prepared_action":
                return None
            if int(metadata.get("definition_version", -1)) != int(task.version):
                return None  # task was edited after preparation — stale
            action = validate_prepared_action(metadata.get("action"))
        except (TaskContractError, TypeError, ValueError):
            return None
        snapshot = occurrence.action_snapshot
        if not isinstance(snapshot, list) or len(snapshot) != 1 or not isinstance(snapshot[0], dict):
            return None
        snapshot_name = snapshot[0].get("name") or snapshot[0].get("tool")
        if action["name"] != snapshot_name:
            return None
        policy = derive_policy(instruction)
        try:
            validate_prepared_arguments(action["arguments"], policy)
        except PreparationPolicyError:
            return None
        return [action]

    async def _prepare_calls(
        self,
        templates: list[dict[str, Any]],
        instruction: str,
        execution_context: ToolContext | None = None,
        *,
        attempted_candidates: list[dict[str, Any]] | None = None,
        routing: dict[str, Any] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Bounded preparation loop owned by the coordinator.

        Each round runs the preparation seam ONCE and re-proves BOTH the
        structure (task's own tools, same order, same count) and the
        deterministic content policy. Content-policy rejections are
        regenerated (the enforced policy is stated in every round's prompt),
        up to ``MAX_PREPARATION_ATTEMPTS`` total rounds, then fail closed.
        Structural violations (tool-name swap, wrong action count) raise
        immediately — regeneration cannot fix them. TimeoutError propagates
        (retryable under the existing failure contract).
        """
        preparator = self.preparator
        if preparator is None:
            preparator = _default_preparator()
        if preparator is None:
            raise TaskPreparationError("task preparation authority is unavailable")
        owner_id = self.owner_id
        tz_str = execution_context.tz_str if execution_context is not None else "UTC"
        attempted = (
            attempted_candidates if attempted_candidates is not None else []
        )
        # Single-round seam preferred: the coordinator owns the attempt
        # budget. Preparators implementing only the legacy self-looping
        # ``prepare_validated`` interface stay supported through the fallback.
        prepare = getattr(preparator, "prepare", None)
        if prepare is None:
            prepare = preparator.prepare_validated
        policy = derive_policy(instruction)
        passes_attempts = _call_supports_keyword(prepare, "attempted_candidates")
        passes_routing = _call_supports_keyword(prepare, "routing")
        last_error: Exception | None = None
        evidence_error: TaskPreparationError | None = None
        attempt = 0
        for attempt in range(1, MAX_PREPARATION_ATTEMPTS + 1):
            try:
                call_kwargs: dict[str, Any] = {"owner_id": owner_id, "tz_str": tz_str}
                if passes_attempts:
                    # Shared, execution-scoped attempt log: every round sees
                    # the pairs earlier rounds already tried.
                    call_kwargs["attempted_candidates"] = attempted
                if routing is not None and passes_routing:
                    # A task that stored a manual model passes it through the
                    # EXISTING preparator seam; auto tasks send nothing, so
                    # their request is byte-for-byte what it was before.
                    call_kwargs["routing"] = routing
                prepared = await prepare(
                    instruction,
                    [{"name": c["name"], "arguments": c["arguments"]} for c in templates],
                    **call_kwargs,
                )
            except TaskPreparationError as exc:
                if exc.category == "invalid_action_structure":
                    raise  # structural — regeneration cannot fix it
                last_error = exc
                if evidence_error is None and (exc.routing_evidence or exc.provider_matrix):
                    evidence_error = exc
                continue
            # Structural re-proof for the coordinator (defense-in-depth for
            # preparators that do not validate themselves).
            self._validate_prepared_calls(templates, prepared)
            try:
                for call in prepared:
                    validate_prepared_arguments(call.get("arguments", {}), policy)
            except PreparationPolicyError as exc:
                last_error = TaskPreparationError(
                    f"prepared content violates the task policy: {exc}",
                    category="content_policy_rejected",
                    stage="content_policy",
                    policy_violation=exc.code,
                )
                continue
            evidence = getattr(preparator, "last_routing_evidence", None)
            return prepared, (dict(evidence) if isinstance(evidence, dict) else {})
        routed = evidence_error or last_error
        raise TaskPreparationError(
            f"task preparation failed after {attempt} attempts: {last_error}",
            category=getattr(last_error, "category", None),
            stage=getattr(last_error, "stage", "preparation"),
            provider_origin=getattr(last_error, "provider_origin", ""),
            provider_finish_reason=getattr(last_error, "provider_finish_reason", ""),
            policy_violation=getattr(last_error, "policy_violation", ""),
            attempts=attempt,
            provider_attempts=attempted,
            routing_evidence=getattr(routed, "routing_evidence", {}),
            provider_matrix=getattr(routed, "provider_matrix", []),
            routing_reason=getattr(routed, "routing_reason", ""),
        )

    @staticmethod
    def _enforce_content_policy(calls: list[dict[str, Any]], instruction: str) -> None:
        """Fail closed when prepared content violates the task's policy.

        Defense-in-depth at the execution boundary: even a buggy or hostile
        preparator cannot push content that misses the deterministic
        language/length contract into the ToolExecutor.
        """
        policy = derive_policy(instruction)
        if not policy.active:
            return
        for call in calls:
            try:
                validate_prepared_arguments(call.get("arguments", {}), policy)
            except PreparationPolicyError as exc:
                raise TaskPreparationError(
                    f"prepared content violates the task policy: {exc}",
                    category="content_policy_rejected",
                    stage="content_policy",
                    policy_violation=exc.code,
                ) from exc

    @staticmethod
    def _validate_prepared_calls(
        templates: list[dict[str, Any]],
        prepared: list[dict[str, Any]],
    ) -> None:
        """Re-validate prepared calls at the execution boundary (defense-in-depth).

        The coordinator never trusts the preparator: even a buggy or hostile
        preparator cannot swap tool names, add or drop actions, or smuggle a
        non-object argument past this check — only the task's own registered
        tools, in the task's own order, may run.
        """
        if not isinstance(prepared, list) or len(prepared) != len(templates):
            raise TaskPreparationError("prepared actions do not match the task definition")
        for template, action in zip(templates, prepared, strict=True):
            try:
                normalized = validate_prepared_action(action)
            except TaskContractError as exc:
                raise TaskPreparationError(str(exc)) from exc
            if normalized["name"] != template["name"]:
                raise TaskPreparationError("prepared action tool name does not match the task definition")

    @staticmethod
    def _task_routing(occurrence: Any, task: Any) -> dict[str, Any] | None:
        """The occurrence's immutable routing, fail-closed (``None`` = auto).

        The snapshot wins. A historical occurrence created before the column
        existed carries ``{}`` and reads the task row WITHOUT writing it back.
        A stored value that no longer validates stops the occurrence instead
        of quietly routing it through the owner-wide default or a later task
        edit.
        """
        snapshot = getattr(occurrence, "model_routing", None)
        raw = snapshot if snapshot else getattr(task, "model_routing", None)
        if not raw:
            return None
        from backend.ai.task_model_routing import TaskModelRoutingError, normalize_routing

        source = "occurrence snapshot" if snapshot else "task"
        try:
            # STRUCTURE only: execution-time validation must not depend on the
            # transient discovery cache or the curated offline catalog. A
            # stored live-only model stays runnable; the provider itself
            # reports whether the pair exists.
            normalized = normalize_routing(raw, require_catalog=False)
        except TaskModelRoutingError as exc:
            raise TaskPreparationError(
                f"this {source}'s stored model routing is invalid: {exc}",
                category="invalid_model_routing",
                stage="routing",
            ) from exc
        return normalized or None

    @staticmethod
    def _stored_routing(occurrence: Any) -> dict[str, Any]:
        """The routing record a prepare-ahead run persisted, if any."""
        metadata = getattr(occurrence, "result_metadata", None)
        if not isinstance(metadata, dict):
            return {}
        stored = metadata.get("model_routing")
        return dict(stored) if isinstance(stored, dict) else {}

    @staticmethod
    def _routing_metadata(evidence: dict[str, Any]) -> dict[str, Any]:
        """Bounded, content-free routing record for the execution metadata."""
        if not isinstance(evidence, dict) or not evidence:
            return {}
        attempts = evidence.get("attempts")
        bounded: list[dict[str, Any]] = []
        for item in (attempts if isinstance(attempts, list) else [])[:8]:
            if not isinstance(item, dict):
                continue
            bounded.append({
                "provider": str(item.get("provider", ""))[:64],
                "model": str(item.get("model", ""))[:120],
                "outcome": str(item.get("outcome", ""))[:32],
                **(
                    {"category": str(item["category"])[:64]}
                    if item.get("category") else {}
                ),
            })
        return {
            "model_routing": {
                "mode": str(evidence.get("mode", "manual"))[:16],
                "configured_provider": str(evidence.get("configured_provider", ""))[:64],
                "configured_model": str(evidence.get("configured_model", ""))[:120],
                "actual_provider": str(evidence.get("actual_provider", ""))[:64],
                "actual_model": str(evidence.get("actual_model", ""))[:120],
                "fallback_enabled": bool(evidence.get("fallback_enabled")),
                "fallback_occurred": bool(evidence.get("fallback_occurred")),
                "fallback_reason": str(evidence.get("fallback_reason", ""))[:120],
                "attempts": bounded,
            }
        }

    @staticmethod
    def _preparation_updates(task: Any, calls: list[dict[str, Any]]) -> dict[str, Any]:
        """Audit record for a successful AI preparation.

        The occurrence ``preparation_metadata`` schema holds exactly one
        PreparedAction, so single-action occurrences record their prepared
        action; multi-action AI tasks keep execution results only. Diagnostic
        only — never part of the success/failure decision.
        """
        instruction = getattr(task, "ai_instruction", None) if task is not None else None
        if not isinstance(instruction, str) or not instruction.strip() or len(calls) != 1:
            return {}
        try:
            metadata = PreparedAction(
                definition_version=int(getattr(task, "version", 1) or 1),
                action=calls[0],
                prepared_at=datetime.now(timezone.utc).isoformat(),
            ).as_dict()
        except (TaskContractError, TypeError, ValueError):
            return {}
        return {"preparation_metadata": metadata}

    async def _deliver_result(
        self,
        task: Any,
        results: list[Any],
        execution_context: ToolContext,
        occurrence_key: str,
    ) -> None:
        """Deliver the execution result to the task's destination chat when
        the task definition explicitly asked for it (``deliver_result``).

        Best-effort and isolated: a delivery failure is logged and never
        changes the occurrence outcome (the actions already succeeded), and
        the destination always comes from the trusted task definition —
        never from the model.
        """
        if task is None:
            return
        destination = task.notification_destination or {}
        if destination.get("deliver_result") is not True:
            return
        # Scheduled History is a durable checkpoint, never a chat message: its
        # cumulative summary is read from the Summary Archive, and the owner's
        # own chat would only duplicate it into Saved Messages. This also covers
        # definitions persisted before the wizard stopped opting in.
        if any(
            isinstance(action, dict)
            and (action.get("name") or action.get("tool")) == SCHEDULED_HISTORY_ACTION
            for action in (getattr(task, "actions", None) or [])
        ):
            return
        chat_id = destination.get("chat_id")
        if not isinstance(chat_id, int) or chat_id == 0:
            chat_id = self.owner_id
        parts = [str(getattr(item, "message", "") or "").strip() for item in results]
        text = "\n\n".join(part for part in parts if part)
        if not text:
            return
        if len(text) > MAX_RESULT_DELIVERY_CHARS:
            text = text[: MAX_RESULT_DELIVERY_CHARS - 3] + "..."
        telegram = getattr(execution_context, "telegram", None)
        client = getattr(execution_context, "client", None)
        if telegram is None and client is not None:
            from backend.telegram_api import TelegramAPI
            telegram = TelegramAPI(client)
        if telegram is None:
            logger.warning(
                "TASK_RESULT_DELIVERY_UNAVAILABLE task_id=%s occurrence_key=%s",
                task.id, occurrence_key,
            )
            return
        try:
            sent = await asyncio.wait_for(
                telegram.send_message(chat_id, text), timeout=RESULT_DELIVERY_TIMEOUT_SECONDS
            )
            # Result delivery is a message emitted by a scheduled occurrence:
            # record its exact identity so Intelligent Reaction never evaluates it.
            note_scheduled_send(sent)
            logger.info(
                "TASK_RESULT_DELIVERED task_id=%s occurrence_key=%s chat_id=%s",
                task.id, occurrence_key, chat_id,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "TASK_RESULT_DELIVERY_FAILED task_id=%s occurrence_key=%s exception=%s",
                task.id, occurrence_key, type(exc).__name__,
            )

    async def handle_failure(
        self,
        occurrence: OccurrenceRecord,
        error: BaseException | str,
        *,
        successful: int = 0,
        action_count: int = 0,
        metadata: dict[str, Any] | None = None,
        runs: list[dict[str, Any]] | None = None,
    ) -> TaskExecutionResult:
        decision = classify_failure(error)
        # A preparation failure knows its own bounded category/stage; the
        # generic classifier would collapse every one of them into
        # ``unclassified``, which is exactly the evidence this record must keep.
        failure_class = decision.reason
        diagnostics: dict[str, Any] = {}
        if isinstance(error, TaskPreparationError):
            failure_class = error.category
            diagnostics = {
                "failure_stage": error.stage,
                "preparation_attempts": error.attempts,
            }
            if error.routing_reason:
                # A ROUTING failure persists its precise reason; non-routing
                # preparation failures keep their existing bounded record.
                diagnostics["failure_reason"] = error.routing_reason
            if error.provider_origin:
                diagnostics["provider_failure_origin"] = error.provider_origin
            if error.provider_finish_reason:
                diagnostics["provider_finish_reason"] = error.provider_finish_reason
            if error.policy_violation:
                diagnostics["policy_violation"] = error.policy_violation
            if error.provider_attempts:
                diagnostics["provider_attempts"] = error.provider_attempts
            if error.provider_matrix:
                # A FAILED execution keeps the manager's provider matrix and
                # routing evidence; they are not success-only diagnostics.
                diagnostics["provider_matrix"] = error.provider_matrix
            if error.routing_evidence:
                diagnostics.update(self._routing_metadata(error.routing_evidence))
            logger.warning(
                "TASK_PREPARATION_FAILED task_id=%s occurrence_key=%s category=%s "
                "stage=%s attempts=%s origin=%s violation=%s",
                occurrence.task_id, occurrence.occurrence_key, error.category,
                error.stage, error.attempts, error.provider_origin or "-",
                error.policy_violation or "-",
            )
        # An action failure that happened AFTER a successful model decision
        # still persists that decision: the execution record must show which
        # configured/actual pair served the occurrence.
        if isinstance(metadata, dict):
            stored_routing = metadata.get("model_routing")
            if isinstance(stored_routing, dict) and stored_routing:
                diagnostics.setdefault("model_routing", stored_routing)
            stored_matrix = metadata.get("provider_matrix")
            if isinstance(stored_matrix, list) and stored_matrix:
                diagnostics.setdefault(
                    "provider_matrix", _compact_provider_matrix(stored_matrix)
                )
        error_metadata = _bounded_metadata({
            "error_class": failure_class,
            "attempt": occurrence.attempt,
            "action_count": action_count,
            "successful_action_count": successful,
            **({ACTION_RUNS_KEY: runs} if runs else {}),
            **diagnostics,
        })
        if decision.classification == FailureClass.RETRYABLE and can_retry(occurrence.attempt):
            retry_at = occurrence.updated_at + retry_delay(occurrence.attempt)
            updated = await self.repository.transition_occurrence(
                self.owner_id,
                occurrence.task_id,
                occurrence.occurrence_key,
                "retry_pending",
                current=occurrence,
                retry_at=retry_at,
                attempt=occurrence.attempt + 1,
                error_metadata=error_metadata,
            )
            occurrence_trace(
                "terminal_outcome",
                outcome="retry_pending" if updated else "unknown",
                category=decision.reason,
                next_attempt=occurrence.attempt + 1,
            )
            return TaskExecutionResult(
                False,
                "retry_pending" if updated else "unknown",
                action_count,
                successful,
                decision.reason,
                metadata,
            )
        return await self._fail(
            occurrence, failure_class, successful, action_count, metadata, runs,
            extra=diagnostics,
        )

    async def _fail(
        self,
        occurrence: OccurrenceRecord,
        error: str,
        successful: int,
        count: int,
        metadata: dict[str, Any] | None = None,
        runs: list[dict[str, Any]] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> TaskExecutionResult:
        safe_error = str(error)[:512]
        error_metadata = _bounded_metadata({
            "error_class": safe_error,
            "attempt": occurrence.attempt,
            "action_count": count,
            "successful_action_count": successful,
            **({ACTION_RUNS_KEY: runs} if runs else {}),
            **(extra or {}),
        })
        updated = await self.repository.transition_occurrence(
            self.owner_id, occurrence.task_id, occurrence.occurrence_key,
            "failed", current=occurrence, error_metadata=error_metadata,
        )
        occurrence_trace(
            "terminal_outcome", outcome="failed" if updated else "unknown",
            category="terminal_failure",
        )
        return TaskExecutionResult(False, "failed" if updated else "unknown", count, successful, safe_error, metadata or error_metadata)
