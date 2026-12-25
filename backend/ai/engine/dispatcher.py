"""
Dispatcher — the execution spine of the AI Engine.

The dispatcher receives an ``AIRequest`` and drives it through every
layer in the exact, fixed order:

    1. Conversation Runtime  → ConversationContext
    2. Prompt Builder        → PromptPackage
    3. Provider Manager      → active Provider name
    4. Provider              → ProviderResponse
    5. Conversation Update   → history + tokens recorded
    6. Result                → EngineResult

No layer is skipped. Any exception raised inside a layer is caught and
converted into an ``EngineResult(success=False)`` — the engine never
propagates an uncaught exception.

The dispatcher measures wall-clock latency for the whole run, invokes
hooks at each lifecycle point, and records metrics. It owns no state
of its own beyond what is injected (conversation manager, prompt
builder, provider manager, hooks, metrics).

Intent boundary: no step here reads the owner's message to decide WHAT to do.
There is no local command parser, no keyword/cadence detector and no
provider-free fast path that turns user text into a tool call. The AI
interprets intent; the dispatcher validates what the AI proposed, resolves it
through the existing ``ToolRegistry``/``ToolExecutor``, and records the result.
The only pre-provider steps are the confirmation round-trip and the isolated
media boundary, neither of which routes natural-language intent.
"""
from __future__ import annotations
from backend.helper import symbols as sym

import asyncio
import json
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from backend.ai.actions import parse_action_text
from backend.ai.confirmation import (
    CONFIRMATION_ALREADY_PENDING_TEXT,
    PendingConfirmationStore,
    _expired_text,
    confirmation_request_text,
    is_explicit_confirmation,
)
from backend.ai.continuation_diagnostic import schedule_continuation_diagnostic
from backend.ai.engine.hooks import NOOP_HOOKS, EngineHooks, safe_call
from backend.ai.engine.metrics import EngineMetrics
from backend.ai.engine.result import EngineResult
from backend.ai.engine.telemetry import telemetry
from backend.ai import language as language_ai
from backend.ai import latency as ai_latency
from backend.ai.memory.limits import MEMORY_READ_TIMEOUT_S
from backend.ai.prompt.builder import PromptBuilder
from backend.ai.proactive import PROACTIVE_AUTHORIZED_RULES, has_proactive_authorization
from backend.ai.providers.base import ProviderResponse
from backend.ai.providers.manager.manager import ProviderManager
from backend.ai.providers.registry.registry import ProviderRegistry
from backend.ai.runtime.manager import ConversationManager
from backend.ai.session.request import AIRequest
from backend.ai.tools import lifecycle as tool_events
from backend.ai.tools.executor import ToolExecutor, ToolExecutionResult
from backend.ai.tools.registry import ToolRegistry, create_default_registry
from backend.ai.tools.context import ToolContext

logger = logging.getLogger(__name__)

MAX_TOOL_ROUNDS = 3

#: History-processing tools already perform their own LLM work. Repeating an
#: identical call after success, or chaining more than this many executions in
#: one request, only reprocesses the same history and burns provider time.
MAX_HISTORY_AI_TOOL_CALLS = 2
_HISTORY_AI_TOOLS = frozenset({"summarize_history", "translate_history"})


class _SkipSalvage(Exception):
    """Internal sentinel: nothing left to salvage at the round limit."""

#: Safe, bounded rejection messages. They name the supported catalog, never the
#: rejected value or any internal detail.
LANGUAGE_INVALID_REQUEST = (
    "Unsupported output language requested. Choose one of: "
    + ", ".join(entry.label for entry in language_ai.CATALOG)
    + "."
)
LANGUAGE_INVALID_PREFERENCE = (
    "The stored AI content language is not valid. Set a supported output "
    "language in AI Settings."
)
#: Safe prompt representation of a stored language the catalog cannot read.
#: The raw value never reaches the model.
LANGUAGE_INVALID_PREFERENCE_LABEL = "Unavailable (invalid stored preference)"

#: Distinguishes an omitted ``record=`` argument from a supplied ``None`` (the
#: first read failed). Without this sentinel a failed read would trigger a
#: SECOND repository read, letting the language decision and the prompt use
#: different snapshots.
_PREFERENCE_RECORD_UNSET = object()

# Deterministic READ tools whose successful results are authoritative: they
# are delivered EXACTLY as the tool produced them, never re-interpreted or
# replaced by a continuation provider round, which would let the model
# paraphrase or contradict real data.
#   get_bio   — production: a real bio was regenerated as unrelated text.
#   task_list — production: the tool returned the owner's tasks and the model
#               answered from stale context instead ("...it may have completed
#               or been removed"), which the fresh tool result contradicted.
#   translate_history / summarize_history — the tool's text IS the deliverable
#               (a translation is line-per-message, a summary is model prose): a
#               continuation round could paraphrase it, and the result is far
#               too large to re-inject into a prompt. The tool already performed
#               the LLM work through the same ProviderManager.
#   preview_save — the tool's text IS the item's PERSISTED metadata, formatted
#               once by ``retrieve_service.format_preview`` from the stored
#               row. A continuation round made the model re-state that
#               metadata in its own words — i.e. the owner saw freshly
#               composed values instead of the stored ones.
_VERBATIM_READ_TOOLS = frozenset(
    {"get_bio", "task_list", "translate_history", "summarize_history", "preview_save"}
)

# Read-then-act continuation policy (no tool-name subset any more): a read is a
# PREREQUISITE for a later action just as often outside the task lifecycle: "pause task 11" needed task_list's CURRENT version (and
# task_transition's CAS check), but "preview save 3 then rename it", "what's my
# bio, then set it to ..." and a translate/summarize followed by "now send it"
# are the same shape. The short-circuit therefore defers the verbatim text for
# ONE continuation round for EVERY verbatim read tool (see
# ``verbatim_read_pending`` in ``dispatch``) instead of a hard-coded subset.
# The anti-paraphrase guarantee is unchanged: when the continuation produces no
# tool call, the tool's own text is delivered verbatim.


_PARAM_DESCRIPTION_CHARS = 60


def _render_param(name: str, descriptor: Any, required: bool) -> str:
    """Render one declared parameter as ``name*(type: description)``.

    ``*`` marks a DECLARED required parameter (never inferred from a missing
    ``default``); the type and description come from the registry descriptor,
    and the description is whitespace-normalized and bounded so all 55 tools
    stay a compact prompt block.
    """
    param_type = "any"
    description = ""
    if isinstance(descriptor, dict):
        raw_type = descriptor.get("type")
        if isinstance(raw_type, str) and raw_type.strip():
            param_type = raw_type.strip()
        raw_description = descriptor.get("description")
        if isinstance(raw_description, str):
            description = " ".join(raw_description.split())
    if len(description) > _PARAM_DESCRIPTION_CHARS:
        description = description[: _PARAM_DESCRIPTION_CHARS - 1].rstrip() + "…"
    mark = "*" if required else ""
    if description:
        return f"{name}{mark}({param_type}: {description})"
    return f"{name}{mark}({param_type})"


_BLOCKED_FINISH_TOKENS = ("SAFETY", "RECITATION", "CONTENT_FILTER", "BLOCKED")
_TRUNCATED_FINISH_TOKENS = ("MAX_TOKENS", "LENGTH", "TRUNCATED")

# Appended as an extra user turn for the bounded recovery retry. It nudges the
# model to emit a structured tool call / JSON action instead of prose, without
# altering conversation history. Any action still passes through the local
# parser + validator before execution, so the nudge never weakens safety.
_ENFORCE_ACTION_NUDGE = (
    "If the user's request asks you to do something that any available tool "
    "can perform, respond with ONLY a native tool call or a single JSON "
    "action object — no prose, no questions, no permission explanations. "
    "If the request is purely conversational, answer normally."
)


def _is_blocked_finish(reason: str) -> bool:
    """True when the provider finish reason indicates a blocked response."""
    upper = (reason or "").upper()
    return any(tok in upper for tok in _BLOCKED_FINISH_TOKENS)


def _is_truncated_finish(reason: str) -> bool:
    """True when the provider finish reason indicates token truncation."""
    upper = (reason or "").upper()
    return any(tok in upper for tok in _TRUNCATED_FINISH_TOKENS)


def _accumulate_usage(target: dict[str, int], source: dict[str, Any]) -> None:
    """Add ``source``'s reported usage into ``target`` once.

    Missing/zero fields contribute nothing; nothing is ever invented.
    """
    for key in target:
        target[key] += int(source.get(key, 0) or 0)


class Dispatcher:
    """Drives an ``AIRequest`` through every AI layer and returns an ``EngineResult``."""

    __slots__ = (
        "_conversation",
        "_prompt_builder",
        "_providers",
        "_provider_manager",
        "_hooks",
        "_metrics",
        "_tool_registry",
        "_tool_executor",
        "_memory_manager",
        "_confirmation_store",
        "_ai_request_times",
    )

    def __init__(
        self,
        conversation: ConversationManager,
        prompt_builder: PromptBuilder,
        providers: ProviderRegistry | ProviderManager,
        hooks: EngineHooks | None = None,
        metrics: EngineMetrics | None = None,
        tool_registry: ToolRegistry | None = None,
        tool_executor: ToolExecutor | None = None,
        memory_manager: Any | None = None,
    ) -> None:
        self._conversation = conversation
        self._prompt_builder = prompt_builder
        if isinstance(providers, ProviderManager):
            self._provider_manager = providers
            self._providers = providers.registry
        else:
            self._provider_manager = ProviderManager(providers)
            self._providers = providers
        self._hooks = hooks or NOOP_HOOKS
        self._metrics = metrics or EngineMetrics()
        self._tool_registry = tool_registry
        self._tool_executor = tool_executor
        self._memory_manager = memory_manager
        # Bounded in-memory pending-owner-approval state (see
        # backend/ai/confirmation.py). Lives on the Dispatcher because the
        # Dispatcher is the orchestration boundary that creates and consumes
        # confirmations; per-instance ownership also isolates tests.
        self._confirmation_store = PendingConfirmationStore()
        # Per-owner AI request rate limiter (documented 10 requests/minute).
        # Independent of the outbound bandwidth governor.
        self._ai_request_times: dict[Any, deque[float]] = {}

    @property
    def metrics(self) -> EngineMetrics:
        return self._metrics

    def set_tool_executor(self, executor: ToolExecutor | None) -> None:
        """Attach or replace the ToolExecutor used by the tool loop.

        Called by the Engine when tools are wired at runtime so the
        dispatcher never runs with a stale ``None`` executor reference.
        """
        self._tool_executor = executor

    def set_tool_registry(self, registry: ToolRegistry | None) -> None:
        """Attach the registry used for provider tool definitions."""
        self._tool_registry = registry

    async def dispatch(
        self,
        request: AIRequest,
        status_callback: Callable[[str], Awaitable[None]] | None = None,
    ) -> EngineResult:
        """Execute ``request`` through the full pipeline. Never raises."""
        start = time.perf_counter()
        warnings: list[str] = []
        errors: list[str] = []
        metadata: dict[str, Any] = {"stages": []}

        rid = getattr(request, "request_id", "") or ""

        def _stage(stage: str) -> None:
            if not rid:
                return
            try:
                from backend.ai import diagnostics as ai_diag
                ai_diag.set_stage(rid, stage)
            except Exception:
                pass

        def _mark_success(stage: str) -> None:
            try:
                from backend.ai import diagnostics as ai_diag
                ai_diag.mark_success(stage)
            except Exception:
                pass

        def _provider_failure_type(candidate: ProviderResponse) -> str:
            candidate_metadata = candidate.metadata or {}
            if candidate_metadata.get("failure_type"):
                return str(candidate_metadata["failure_type"])
            if candidate_metadata.get("fallback_exhausted"):
                return "fallback_exhausted"
            return "provider_failure" if not candidate.success else ""

        provider_call_count = 0
        provider_total_elapsed = 0.0
        provider_first_started_at = 0.0

        async def _provider_chat(
            provider_messages: list[dict[str, Any]],
            *,
            call_label: str,
            **kwargs: Any,
        ) -> ProviderResponse:
            """Call the existing provider mesh and update one request record."""
            nonlocal provider_call_count, provider_total_elapsed, provider_first_started_at
            provider_call_count += 1
            started_at = time.perf_counter()
            started_wall = time.time()
            if provider_first_started_at == 0.0:
                provider_first_started_at = started_wall
            try:
                from backend.ai import diagnostics as ai_diag
                ai_diag.update_request(
                    rid,
                    provider_started_at=provider_first_started_at,
                    provider_last_started_at=started_wall,
                    provider_call_count=provider_call_count,
                    provider_call_label=call_label,
                )
            except Exception:
                pass
            logger.debug(
                "AI_PROVIDER_CALL_START id=%s call=%s attempt=%d",
                rid or "-", call_label, provider_call_count,
            )
            try:
                candidate = await self._provider_manager.chat(provider_messages, **kwargs)
            except asyncio.CancelledError:
                elapsed = time.perf_counter() - started_at
                provider_total_elapsed += elapsed
                ai_latency.record_stage(
                    "provider_request", elapsed * 1000.0,
                    ai_latency.OUTCOME_CANCELLED, call=call_label,
                    attempt=provider_call_count,
                )
                try:
                    from backend.ai import diagnostics as ai_diag
                    ai_diag.update_request(
                        rid,
                        provider_completed=False,
                        provider_cancelled=True,
                        provider_cancellation_requested=True,
                        provider_cancellation_completed=True,
                        provider_last_elapsed_s=round(elapsed, 3),
                        provider_elapsed_s=round(provider_total_elapsed, 3),
                        provider_failure_type="cancelled",
                        provider_failed_at=time.time(),
                    )
                except Exception:
                    pass
                logger.warning(
                    "AI_PROVIDER_CALL_CANCELLED id=%s call=%s elapsed_s=%.3f",
                    rid or "-", call_label, elapsed,
                )
                raise
            except Exception as exc:
                elapsed = time.perf_counter() - started_at
                provider_total_elapsed += elapsed
                ai_latency.record_stage(
                    "provider_request", elapsed * 1000.0,
                    (
                        ai_latency.OUTCOME_TIMEOUT
                        if isinstance(exc, asyncio.TimeoutError)
                        else ai_latency.OUTCOME_FAILED
                    ),
                    call=call_label,
                    attempt=provider_call_count,
                )
                try:
                    from backend.ai import diagnostics as ai_diag
                    ai_diag.update_request(
                        rid,
                        provider_completed=False,
                        provider_failed=True,
                        provider_last_elapsed_s=round(elapsed, 3),
                        provider_elapsed_s=round(provider_total_elapsed, 3),
                        provider_failure_type="exception",
                        provider_exception_type=type(exc).__name__,
                        provider_failed_at=time.time(),
                    )
                except Exception:
                    pass
                logger.warning(
                    "AI_PROVIDER_CALL_FAILURE id=%s call=%s exception_type=%s elapsed_s=%.3f",
                    rid or "-", call_label, type(exc).__name__, elapsed,
                )
                raise

            elapsed = time.perf_counter() - started_at
            provider_total_elapsed += elapsed
            candidate_metadata = candidate.metadata or {}
            candidate_failure = _provider_failure_type(candidate)
            ai_latency.record_stage(
                "provider_request",
                elapsed * 1000.0,
                ai_latency.OUTCOME_OK if candidate.success else ai_latency.OUTCOME_FAILED,
                call=call_label,
                attempt=provider_call_count,
                failure_type=candidate_failure or None,
            )
            try:
                from backend.ai import diagnostics as ai_diag
                ai_diag.update_request(
                    rid,
                    provider_completed=True,
                    provider_failed=not candidate.success,
                    provider_last_completed_at=time.time(),
                    provider_last_elapsed_s=round(elapsed, 3),
                    provider_elapsed_s=round(provider_total_elapsed, 3),
                    provider_result_status="success" if candidate.success else "failure",
                    provider_failure_type=candidate_failure,
                    provider_fallback_used=bool(candidate_metadata.get("fallback")),
                    fallback_exhausted=bool(candidate_metadata.get("fallback_exhausted")),
                    provider_matrix_size=(
                        len(candidate_metadata.get("provider_matrix", []))
                        if isinstance(candidate_metadata.get("provider_matrix"), list)
                        else 0
                    ),
                )
            except Exception:
                pass
            # A failed call is reported by AI_PROVIDER_CALL_FAILURE at WARNING;
            # this per-call completion is success-path detail.
            logger.debug(
                "AI_PROVIDER_CALL_COMPLETE id=%s call=%s provider=%s success=%s elapsed_s=%.3f failure_type=%s fallback=%s",
                rid or "-",
                call_label,
                candidate.provider_name or "-",
                candidate.success,
                elapsed,
                candidate_failure or "-",
                bool(candidate_metadata.get("fallback") or candidate_metadata.get("fallback_exhausted")),
            )
            return candidate

        safe_call(self._hooks, "before_execution", request)

        # Per-owner AI request rate limiter (documented 10 requests/minute).
        # Independent of the outbound bandwidth governor and of ProviderManager.
        owner_id = getattr(request, "owner_id", None)
        if isinstance(owner_id, int):
            now_mono = time.monotonic()
            window = self._ai_request_times.setdefault(owner_id, deque())
            while window and now_mono - window[0] > 60.0:
                window.popleft()
            if len(window) >= 10:
                ai_latency.mark_skipped("provider_request", "rate_limited")
                ai_latency.mark_skipped("tool_execution", "rate_limited")
                logger.warning(
                    "AI_REQUEST_RATE_LIMITED owner=%s count=%d", owner_id, len(window)
                )
                return EngineResult(
                    success=False,
                    text="AI request rate limit exceeded (10 requests per minute).",
                    provider_name="",
                    metadata={"rate_limited": True, "owner_id": owner_id},
                )
            window.append(now_mono)

        # Native tool definitions are computed once and passed to every
        # provider round only when this request permits tools. Providers
        # translate this OpenAI-format list into their own API shape (e.g.
        # Gemini functionDeclarations).
        tools_allowed = bool(getattr(request, "allow_tools", True))
        tool_definitions = self._build_tool_definitions() if tools_allowed else []
        chat_kwargs: dict[str, Any] = {"tools": tool_definitions} if tool_definitions else {}
        logger.debug(
            "AI_TOOL_AVAILABILITY id=%s enabled=%s tools=%d",
            rid or "-",
            tools_allowed,
            len(tool_definitions),
        )
        tool_events.emit(
            "AI_TOOL_REQUEST_RECEIVED",
            request_id=rid,
            round_no=0,
            status="received",
            detail=(
                f"tools_enabled={tools_allowed} "
                f"tool_defs={len(tool_definitions)} owner={request.owner_id}"
            ),
            level=logging.DEBUG,
        )

        # ── Stage 1: Conversation Runtime ──
        # The conversation is scoped to the request's own Telegram chat, so
        # two chats of the same owner can never read each other's history.
        conversation_chat_id = int(request.chat_id or 0)
        try:
            session = self._conversation.get_session(
                request.owner_id, chat_id=conversation_chat_id
            )
            if session is None:
                session = self._conversation.create_session(
                    owner_id=request.owner_id,
                    session_id=request.session_id or None,
                    chat_id=conversation_chat_id,
                )
            async with ai_latency.stage("ai_history_restore") as history_span:
                restored = await self._conversation.restore_history(
                    owner_id=request.owner_id,
                    session_id=session.session_id,
                    chat_id=conversation_chat_id,
                )
                history_span.add_meta(count=int(restored or 0))
            if request.user_message:
                self._conversation.add_user_message(
                    owner_id=request.owner_id,
                    content=request.user_message,
                    chat_id=conversation_chat_id,
                )
            metadata["stages"].append("conversation_runtime")
        except Exception as exc:  # noqa: BLE001
            return self._fail(exc, "conversation_runtime", start, errors, metadata)

        # ── Effective content language (ONE resolution per request) ──
        # The explicit request value beats the stored global preference, which
        # beats the English default. The resolved decision travels with the
        # request so the prompt and every tool read the SAME snapshot instead of
        # re-reading preferences. An unsupported value is REJECTED here — it is
        # never silently substituted with English. The Glass UI language is not
        # involved.
        preference_record = self._load_preference_record(request.owner_id)
        preferences = self._load_preferences(
            request.owner_id, record=preference_record,
        )
        language_decision, rejection = self._resolve_content_language(
            request, getattr(preference_record, "language", None),
        )
        if rejection is not None:
            message, scope = rejection
            logger.warning(
                "AI_EXEC_TRACE request_id=%s stage=language_rejected source=%s",
                rid or "-", scope,
            )
            metadata.setdefault("stages", []).append("language")
            metadata["language_rejected"] = scope
            metadata["token_source"] = "unavailable"
            return EngineResult(
                success=False,
                errors=[message],
                metadata=metadata,
            )
        request.metadata["prompt_preferences"] = preferences
        request.metadata["language_decision"] = language_decision
        request.metadata["global_language"] = (
            getattr(preferences, "language", "") or language_ai.DEFAULT_CODE
        )
        metadata["language"] = language_decision.as_metadata()

        # ── Pending owner confirmation (deterministic, BEFORE any provider ──
        # ── round) ──
        # An explicit confirmation reply to an earlier owner-only tool
        # request is consumed here. The ORIGINAL stored call (frozen tool
        # name + arguments) is re-issued through the SAME ToolExecutor. The
        # model never re-parses the confirmation message, so a pending
        # action can never be re-targeted or re-argued by prose. When no
        # pending action exists, normal (provider) flow continues untouched
        # — conversational yes/no exchanges are never hijacked.
        if tools_allowed and self._tool_executor is not None:
            confirmation = await self._try_consume_confirmation(
                request, rid, status_callback, start, metadata,
            )
            if confirmation is not None:
                ai_latency.mark_skipped("prompt_build", "confirmation_round_trip")
                ai_latency.mark_skipped("provider_request", "confirmation_round_trip")
                ai_latency.mark_skipped("tool_execution", "confirmation_round_trip")
                return confirmation

        # ── Deterministic media request (BEFORE any prompt construction) ──
        # A media target is resolved from the runtime's own identifiers — the
        # replied-to message, or the triggering message itself — so WHICH media
        # is processed is never a model decision. The answer is produced by
        # ``services/media_ai_service`` from its own two-input message list, so
        # a media request never reaches the prompt/context builders and can
        # therefore never carry reply context, the Telegram window or the AI
        # session history to the model.
        if tools_allowed:
            media = await self._try_media_analysis(
                request, rid, status_callback, start, metadata,
            )
            if media is not None:
                ai_latency.mark_skipped("prompt_build", "media_analysis")
                ai_latency.mark_skipped("provider_request", "media_analysis")
                ai_latency.mark_skipped("tool_execution", "media_analysis")
                return media

        # ── Stage 2: Prompt Builder ──
        try:
            _stage("PROMPT_BUILD")
            logger.debug("AI_PROMPT_BUILD id=%s", rid or "-")
            # Tool schemas belong to the prompt's tool section, so they are
            # rendered before the build and handed to the Prompt Builder. The
            # full registry renders ~1.9k tokens; adding them after the build
            # would leave that much of the prompt outside the token budget.
            tool_block = ""
            if tools_allowed and self._tool_registry and not self._tool_registry.is_empty():
                tool_block = self._render_tool_schemas(self._tool_registry.list_schemas())
            async with ai_latency.stage("context_build"):
                conversation_context = await self._build_context(request, session)
            # The Telegram surrounding-message snapshot is request-scoped and
            # already fetched (exactly once) by the activation handler. It is
            # attached HERE, so the ContextBuilder stays a pure assembler and
            # no layer below this point reads Telegram for chat context again.
            if request.telegram_context is not None:
                conversation_context = replace(
                    conversation_context, telegram_chat=request.telegram_context
                )
            async with ai_latency.stage("prompt_build"):
                prompt_package = self._prompt_builder.build(
                    conversation_context,
                    tool_block=tool_block,
                )
            safe_call(self._hooks, "after_prompt", prompt_package)
            metadata["stages"].append("prompt_builder")
        except Exception as exc:  # noqa: BLE001
            return self._fail(exc, "prompt_builder", start, errors, metadata)

        # ── Stage 3: Provider Manager ──
        try:
            provider_name = self._provider_manager.get_active_name()
            metadata["stages"].append("provider_manager")
            logger.debug(
                "AI_EXEC_TRACE request_id=%s stage=provider_selected provider=%s",
                rid or "-", provider_name,
            )
        except Exception as exc:  # noqa: BLE001
            return self._fail(exc, "provider_manager", start, errors, metadata)

        # Provider attempts superseded by a retry/recovery must still
        # contribute their reported usage. Accumulated here and merged into
        # the final usage dict so no provider response is ever lost or
        # double-counted.
        discarded_usage: dict[str, int] = {
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
        }

        # ── Stage 4: Provider + Tool Loop ──
        try:
            messages = self._build_messages(prompt_package)
            # Per-request proactive initiative: when — and only when — the
            # owner's OWN message explicitly authorizes additional useful
            # work, ONE bounded rules message is inserted before the user
            # input (the shared detector is fail-closed, so a plain request
            # produces byte-identical messages to before). The bound stated
            # there is the already-enforced MAX_TOOLS_PER_TURN / MAX_ACTIONS
            # value of 5 — no existing limit changes.
            proactive_authorized = has_proactive_authorization(request.user_message)
            metadata["proactive_authorized"] = proactive_authorized
            if proactive_authorized:
                insert_at = len(messages)
                if messages and messages[-1].get("role") == "user":
                    insert_at = len(messages) - 1
                messages.insert(
                    insert_at,
                    {"role": "system", "content": PROACTIVE_AUTHORIZED_RULES},
                )
                logger.debug(
                    "AI_EXEC_TRACE id=%s stage=proactive_authorized max_tools=%s",
                    rid or "-", 5,
                )
            _stage("PROVIDER_REQUEST")
            logger.debug("AI_PROVIDER_REQUEST_START id=%s provider=%s", rid or "-", provider_name)
            logger.debug(
                "AI_EXEC_TRACE request_id=%s stage=provider_request provider=%s",
                rid or "-", provider_name,
            )
            response: ProviderResponse = await _provider_chat(
                messages, call_label="initial", **chat_kwargs
            )
            # Execution-telemetry facts travel with the FINAL response object;
            # every later round is max-merged so a retry anywhere in the chain
            # is never lost.
            provider_usage_reported = any(
                int(response.usage.get(k, 0) or 0) > 0
                for k in ("prompt_tokens", "completion_tokens", "total_tokens")
            )
            retry_count = int(response.metadata.get("ai_retry_count", 0) or 0)
            fallback_used = bool(response.metadata.get("fallback"))
            model_fallback_used = bool(response.metadata.get("model_fallback"))
            fallback_to_model = str(response.metadata.get("fallback_to_model") or "")
            failure_type = _provider_failure_type(response)

            def _reject_disabled_tool_calls(candidate: ProviderResponse) -> ProviderResponse:
                nonlocal failure_type
                if tools_allowed or not candidate.tool_calls:
                    return candidate
                errors.append("AI tools are disabled for this request")
                failure_type = "tools_disabled"
                blocked_metadata = dict(candidate.metadata or {})
                blocked_metadata["failure_type"] = "tools_disabled"
                blocked_metadata["tool_calls_blocked"] = len(candidate.tool_calls)
                metadata["tool_calls_blocked"] = blocked_metadata["tool_calls_blocked"]
                logger.warning(
                    "AI_TOOL_CALL_BLOCKED id=%s provider=%s count=%d",
                    rid or "-", candidate.provider_name or provider_name,
                    blocked_metadata["tool_calls_blocked"],
                )
                return replace(
                    candidate,
                    text="",
                    success=False,
                    tool_calls=[],
                    metadata=blocked_metadata,
                )

            response = _reject_disabled_tool_calls(response)
            _mark_success("PROVIDER_REQUEST")
            logger.debug(
                "AI_PROVIDER_RESPONSE id=%s provider=%s success=%s",
                rid or "-", response.provider_name or provider_name, response.success,
            )
            logger.debug(
                "AI_EXEC_TRACE request_id=%s stage=provider_response success=%s "
                "structured=%s tool_calls=%d",
                rid or "-", response.success, bool(response.tool_calls),
                len(response.tool_calls or []),
            )
            if not response.success:
                ftype = (response.metadata or {}).get("failure_type", "unknown")
                logger.warning(
                    "AI_PROVIDER_FAILURE_CATEGORY id=%s provider=%s category=%s",
                    rid or "-", response.provider_name or provider_name, ftype,
                )

            # Bounded retry for a transient EMPTY provider response (a
            # "thinking stall" where the model returns finish_reason=stop with
            # no text and no tool call). This is NOT a permanent-config retry
            # and never re-runs tools — no tool has executed at this point, so
            # a destructive save/delete cannot double-run. The retry appends
            # a format-enforcement nudge so a stall does not just repeat itself.
            finish_reason = (response.metadata or {}).get("finish_reason", "")
            if (
                response.success
                and not response.text
                and not response.tool_calls
                and not _is_blocked_finish(finish_reason)
                and not _is_truncated_finish(finish_reason)
            ):
                logger.info(
                    "AI_PROVIDER_EMPTY_RESPONSE_RETRY id=%s provider=%s",
                    rid or "-", response.provider_name or provider_name,
                )
                retry_messages = self._append_action_nudge(messages)
                retry_response: ProviderResponse = await _provider_chat(
                    retry_messages, call_label="empty_retry", **chat_kwargs
                )
                provider_usage_reported = provider_usage_reported or any(
                    int(retry_response.usage.get(k, 0) or 0) > 0
                    for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                )
                retry_count = max(
                    retry_count, int(retry_response.metadata.get("ai_retry_count", 0) or 0)
                )
                fallback_used = fallback_used or bool(retry_response.metadata.get("fallback"))
                model_fallback_used = model_fallback_used or bool(
                    retry_response.metadata.get("model_fallback")
                )
                fallback_to_model = (
                    str(retry_response.metadata.get("fallback_to_model") or "")
                    or fallback_to_model
                )
                if not retry_response.success:
                    failure_type = _provider_failure_type(retry_response)
                if retry_response.success and (retry_response.text or retry_response.tool_calls):
                    # The superseded empty attempt still consumed provider
                    # usage — retain it before the response is replaced.
                    _accumulate_usage(discarded_usage, response.usage)
                    retry_meta = dict(retry_response.metadata or {})
                    retry_meta["ai_retry_count"] = int(retry_meta.get("ai_retry_count", 0)) + 1
                    retry_response = replace(retry_response, metadata=retry_meta)
                    # The nudge-retry above is a real retry for telemetry.
                    retry_count = max(
                        retry_count, int(retry_meta["ai_retry_count"])
                    )
                    response = _reject_disabled_tool_calls(retry_response)
                    logger.debug("AI_PROVIDER_EMPTY_RESPONSE_RETRY_RECOVERED id=%s", rid or "-")

            safe_call(self._hooks, "after_provider", response)
            metadata["stages"].append("provider")
        except Exception as exc:  # noqa: BLE001
            return self._fail(exc, "provider", start, errors, metadata)

        # A provider retry must obey the same request capability boundary as
        # the first response. This final guard also covers custom providers
        # that attach tool calls outside the normal initial response path.
        if not tools_allowed and response.tool_calls:
            blocked_count = len(response.tool_calls)
            response = replace(
                response,
                text="",
                success=False,
                tool_calls=[],
                metadata={
                    **(response.metadata or {}),
                    "failure_type": "tools_disabled",
                    "tool_calls_blocked": blocked_count,
                },
            )
            metadata["tool_calls_blocked"] = blocked_count
            failure_type = "tools_disabled"
            errors.append("AI tools are disabled for this request")

        # ── Structured-action fallback: model prose/JSON → tool calls ──
        # When the provider does not emit a native tool call, try the
        # JSON-schema structured-output path. An executable intent becomes
        # concrete tool calls for the SAME ToolExecutor; clarification and
        # rejection outcomes become a deterministic text response.
        structured_action = False
        if tools_allowed and response.success and not response.tool_calls:
            response = self._apply_structured_action(response, request, rid)
            structured_action = bool(response.tool_calls)

            # Recovery: the model returned prose that the JSON action parser
            # could not resolve into an action.
            # Exactly ONE bounded retry asks the model to emit a structured
            # action. No tool has run yet, so a destructive save/delete can
            # never double-execute. If the retry still yields prose, the
            # original prose is kept as the conversational answer.
            if (
                not structured_action
                and not response.metadata.get("ai_action")
                and response.text
            ):
                logger.info(
                    "AI_ACTION_RECOVERY_RETRY id=%s provider=%s",
                    rid or "-", response.provider_name or provider_name,
                )
                try:
                    recovery_messages = self._append_action_nudge(messages)
                    recovery_response: ProviderResponse = await _provider_chat(
                        recovery_messages, call_label="action_recovery", **chat_kwargs
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "AI_ACTION_RECOVERY_RETRY_FAILED id=%s error=%s", rid or "-", exc
                    )
                    recovery_response = ProviderResponse(
                        text="", provider_name=provider_name, success=False,
                        metadata={"failure_type": "network"},
                    )

                recovery_usage_reported = any(
                    int(recovery_response.usage.get(k, 0) or 0) > 0
                    for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                )
                if recovery_response.success and recovery_response.tool_calls:
                    # The superseded prose response still consumed provider
                    # usage — retain it before the response is replaced.
                    _accumulate_usage(discarded_usage, response.usage)
                    provider_usage_reported = provider_usage_reported or recovery_usage_reported
                    # Native tool call from the recovery response — use it
                    # directly (the nudge produced the structured output).
                    response = recovery_response
                    structured_action = True
                    logger.debug("AI_ACTION_RECOVERY_RETRY_RECOVERED id=%s", rid or "-")
                elif recovery_response.success and recovery_response.text:
                    candidate = self._apply_structured_action(recovery_response, request, rid)
                    if candidate.tool_calls:
                        _accumulate_usage(discarded_usage, response.usage)
                        provider_usage_reported = provider_usage_reported or recovery_usage_reported
                        response = candidate
                        structured_action = True
                        logger.debug("AI_ACTION_RECOVERY_RETRY_RECOVERED id=%s", rid or "-")
                    elif candidate.metadata.get("ai_action"):
                        # A clarify/invalid/unsupported action is a real
                        # deterministic outcome — prefer it over raw prose.
                        _accumulate_usage(discarded_usage, response.usage)
                        provider_usage_reported = provider_usage_reported or recovery_usage_reported
                        response = candidate

            if response.metadata.get("ai_action"):
                metadata["ai_action"] = {
                    "action": response.metadata.get("ai_action"),
                    "kind": response.metadata.get("ai_action_kind"),
                    "target": response.metadata.get("ai_action_target"),
                }

        all_tool_results: list[dict[str, Any]] = []
        completed_search_queries: set[str] = set()
        # Usage accumulation: the final response plus every superseded
        # retry/recovery attempt, merged with all continuation rounds. Each
        # provider response is counted exactly once — discarded attempts enter
        # through ``discarded_usage``, the final response through its own usage
        # dict, continuation rounds are added below — and nothing is
        # double-counted.
        usage: dict[str, int] = {
            "prompt_tokens": int(response.usage.get("prompt_tokens", 0)) + discarded_usage["prompt_tokens"],
            "completion_tokens": int(response.usage.get("completion_tokens", 0)) + discarded_usage["completion_tokens"],
            "total_tokens": int(response.usage.get("total_tokens", 0)) + discarded_usage["total_tokens"],
        }
        accumulated_finish_reasons: list[str] = []
        if response.metadata.get("finish_reason"):
            accumulated_finish_reasons.append(response.metadata["finish_reason"])

        tool_rounds_executed = 0
        rounds_exhausted = False
        # Distinguishes "the current round's calls were executed" from "a
        # continuation just produced fresh calls that have not run yet" so
        # the exhaustion handler never re-executes and never discards.
        last_round_executed = False
        # Verbatim read result held back for one continuation round so a
        # read-then-act request can finish (see the deferral inside the loop).
        verbatim_read_pending: str | None = None
        completed_history_text: str | None = None
        completed_history_keys: set[tuple[str, str]] = set()
        history_calls_executed = 0
        round_execution_failed = False
        # A tool result that EXECUTED but could not be written to conversation
        # history is its own condition -- never reported as "not executed".
        tool_result_recording_failed = False

        for round_num in range(MAX_TOOL_ROUNDS):
            round_no = round_num + 1
            if not response.success:
                break
            if not response.tool_calls:
                # A successful response with no tool call is a distinct outcome
                # from a rejected or unexecuted tool call: name it explicitly.
                tool_events.emit(
                    "AI_TOOL_CALLS_EMPTY",
                    request_id=rid,
                    round_no=round_no,
                    provider=response.provider_name or provider_name,
                    model=self._response_model(response, request),
                    status="no_tool_calls",
                    detail=f"text_chars={len(response.text or '')}",
                    level=logging.DEBUG,
                )
                break
            if not self._tool_executor:
                tool_events.emit(
                    "AI_TOOL_EXECUTION_SKIPPED",
                    request_id=rid,
                    round_no=round_no,
                    provider=response.provider_name or provider_name,
                    model=self._response_model(response, request),
                    status="not_executed",
                    error="no_tool_executor",
                    detail=f"calls={len(response.tool_calls)}",
                    level=logging.WARNING,
                )
                warnings.append(
                    "tool_execution_unavailable: no ToolExecutor attached — "
                    "pending tool calls were not executed"
                )
                metadata["tool_executor_missing"] = True
                break

            try:
                _stage("TOOL_PARSE")
                provider_label = response.provider_name or provider_name
                model_label = self._response_model(response, request)
                call_names = [str(tc.get("name", "") or "") for tc in response.tool_calls]
                tool_events.emit(
                    "AI_TOOL_CALLS_RECEIVED",
                    request_id=rid,
                    round_no=round_no,
                    provider=provider_label,
                    model=model_label,
                    status="received",
                    detail=(
                        f"count={len(response.tool_calls)} "
                        f"tools={','.join(tool_events.bounded(n, 40) for n in call_names[:8])}"
                    ),
                    level=logging.DEBUG,
                )
                # Repeated history-processing calls are refused BEFORE the
                # executor: a completed summary/translation is delivered
                # directly instead of reprocessing the same history.
                filtered_calls: list[dict[str, Any]] = []
                suppressed_history: list[str] = []
                for tc in response.tool_calls:
                    tool_name = str(tc.get("name", "") or "")
                    if tool_name in _HISTORY_AI_TOOLS:
                        key = self._history_call_key(tc)
                        if key in completed_history_keys:
                            suppressed_history.append("duplicate_completed")
                            continue
                        if history_calls_executed >= MAX_HISTORY_AI_TOOL_CALLS:
                            suppressed_history.append("history_call_cap")
                            continue
                    filtered_calls.append(tc)
                if suppressed_history:
                    metadata.setdefault("history_tool_calls_suppressed", 0)
                    metadata["history_tool_calls_suppressed"] += len(suppressed_history)
                    warnings.append(
                        "history_tool_call_suppressed: "
                        + ",".join(sorted(set(suppressed_history)))
                    )
                    logger.info(
                        "AI_HISTORY_TOOL_SUPPRESSED id=%s round=%d reasons=%s",
                        rid or "-", round_no, sorted(set(suppressed_history)),
                    )
                    if not filtered_calls:
                        if completed_history_text:
                            response = replace(
                                response, tool_calls=[], text=completed_history_text,
                                success=True,
                            )
                        else:
                            response = replace(response, tool_calls=[])
                        break
                    response = replace(response, tool_calls=filtered_calls)
                _stage("TOOL_EXECUTION")
                per_request_ctx = self._build_tool_context(
                    request, provider=provider_label, model=model_label,
                )
                history_calls_executed += sum(
                    1 for tc in response.tool_calls
                    if str(tc.get("name", "") or "") in _HISTORY_AI_TOOLS
                )
                exec_results = await self._tool_executor.execute_calls(
                    response.tool_calls,
                    owner_id=request.owner_id,
                    session_id=request.session_id,
                    status_callback=status_callback,
                    context_override=per_request_ctx,
                    round_no=round_no,
                )
                # EXECUTION happened. This is recorded BEFORE any history or
                # metadata write, so a later bookkeeping failure can never
                # classify an executed call as "not executed" at the limit.
                tool_rounds_executed = round_num + 1
                last_round_executed = True
                for index, er in enumerate(exec_results):
                    tool_events.emit(
                        "AI_TOOL_RESULT_RETURNED",
                        request_id=rid,
                        round_no=round_no,
                        tool_call_id=(
                            tool_events.call_id(response.tool_calls[index], round_no, index)
                            if index < len(response.tool_calls) else ""
                        ),
                        tool=er.tool_name,
                        provider=provider_label,
                        model=model_label,
                        status=(
                            "confirmation_required" if er.needs_confirmation
                            else ("success" if er.success else "failed")
                        ),
                        elapsed_ms=er.latency_ms,
                        error=tool_events.error_class(er.error),
                        detail=f"index={index + 1} message_chars={len(er.message or '')}",
                        level=(
                            logging.DEBUG if er.success and not er.needs_confirmation
                            else logging.WARNING
                        ),
                    )
                    result_dict = er.as_dict()
                    if er.tool_name == "web_search" and isinstance(er.data, dict):
                        result_dict["query"] = er.data.get("query", "")
                    all_tool_results.append(result_dict)
                    if er.tool_name in _HISTORY_AI_TOOLS and not er.needs_confirmation:
                        if er.success:
                            if index < len(response.tool_calls):
                                completed_history_keys.add(
                                    self._history_call_key(response.tool_calls[index])
                                )
                            completed_history_text = er.message or completed_history_text

                    if er.needs_confirmation:
                        # Not an execution: the confirmation gate below turns
                        # it into a pending owner approval instead of a
                        # history failure.
                        continue
                    # Record EVERY tool outcome (success or failure) so tool
                    # failures never silently disappear from history.
                    marker = sym.OP_SAVE if er.success else sym.STATE_FAILED
                    detail = er.message or er.error or "no message"
                    try:
                        self._conversation.add_tool_result(
                            owner_id=request.owner_id,
                            tool_name=er.tool_name,
                            result=f"{marker} {detail}",
                            chat_id=conversation_chat_id,
                        )
                    except Exception as exc:  # noqa: BLE001
                        # The tool RAN; only recording its outcome failed. A
                        # history write must not abort the round, drop the real
                        # result, or become "the call never executed".
                        tool_result_recording_failed = True
                        warnings.append(
                            f"tool_history_round_{round_num + 1}: "
                            f"{type(exc).__name__}"
                        )
                metadata["tool_results"] = all_tool_results
                metadata["tool_rounds"] = round_num + 1
                metadata["stages"].append(f"tool_execution_round_{round_num + 1}")
                if tool_result_recording_failed:
                    metadata["tool_result_recording_failed"] = True

                # Permission-gated outcomes: create the bounded pending
                # owner approval and stop the round (no continuation round
                # sees the blocked result and no follow-up can re-request it
                # on its own).
                confirmation_text = self._gate_confirmation_results(
                    request, response.tool_calls, exec_results,
                )
                if confirmation_text is not None:
                    metadata["confirmation_pending"] = True
                    response = replace(response, tool_calls=[], text=confirmation_text)
                    break

                # The structured-action path reports the real tool result
                # directly — it never needs a continuation provider round.
                if structured_action:
                    response = replace(response, tool_calls=[], text="")
                    break

                # Verbatim read-authority: a native tool-call round that
                # executed ONLY deterministic read tools must return the
                # real tool results exactly — a continuation round lets the
                # model paraphrase, stylize, or hallucinate the value
                # (production: a real bio was regenerated as unrelated text).
                # Same contract as the structured-action path above.
                if self._read_results_authoritative(response.tool_calls, exec_results):
                    # Live regressions: "pause task 11" resolved to a single
                    # task_list round and the verbatim short-circuit returned
                    # the list, so the requested mutation was never requested
                    # again. The calls already ran, so they are never
                    # re-executed; the verbatim text is delivered below unless
                    # the continuation proves the request continues with a real
                    # tool call. This applies to EVERY verbatim read tool, not
                    # a hard-coded task-only subset.
                    verbatim_read_pending = self._summarize_tool_results(all_tool_results)
                    response = replace(response, tool_calls=[], text="")
                    logger.debug(
                        "AI_EXEC_TRACE id=%s stage=verbatim_tool_result_deferred tools=%s",
                        rid or "-", [er.tool_name for er in exec_results],
                    )
            except Exception as exc:  # noqa: BLE001
                round_execution_failed = True
                warnings.append(f"tool_execution_round_{round_num + 1}: {exc}")
                break

            # A successful search is now available to the model through the
            # normal tool-result continuation. Prevent only equivalent repeat
            # searches; the chat provider still gets one synthesis round so it
            # can answer naturally and evaluate freshness/relevance.
            if self._has_redundant_search_call(response.tool_calls, exec_results, completed_search_queries):
                response = replace(response, tool_calls=[], text=self._summarize_tool_results(all_tool_results))
                break
            completed_search_queries.update(
                str((tc.get("arguments") or {}).get("query") or "").strip().casefold()
                for tc in response.tool_calls
                if tc.get("name") == "web_search"
            )

            continuation_messages = self._build_continuation_messages(messages, response, exec_results)
            continuation_round = round_num + 2
            try:
                _stage("PROVIDER_REQUEST")
                logger.debug("AI_PROVIDER_REQUEST_START id=%s round=%d", rid or "-", continuation_round)
                tool_events.emit(
                    "AI_TOOL_CONTINUATION_STARTED",
                    request_id=rid,
                    round_no=continuation_round,
                    provider=provider_label,
                    model=model_label,
                    status="started",
                    detail=f"tools_executed={len(exec_results)}",
                    level=logging.DEBUG,
                )
                cont_response: ProviderResponse = await _provider_chat(
                    continuation_messages,
                    call_label=f"continuation_{round_num + 1}",
                    **chat_kwargs,
                )
                _mark_success("PROVIDER_REQUEST")
                logger.debug(
                    "AI_PROVIDER_RESPONSE id=%s round=%d success=%s",
                    rid or "-", continuation_round, cont_response.success,
                )
                tool_events.emit(
                    "AI_TOOL_CONTINUATION_COMPLETED",
                    request_id=rid,
                    round_no=continuation_round,
                    provider=cont_response.provider_name or provider_label,
                    model=self._response_model(cont_response, request),
                    status="success" if cont_response.success else "provider_failure",
                    error=(
                        "" if cont_response.success else tool_events.bounded(
                            str((cont_response.metadata or {}).get("failure_type") or "provider_failure"),
                            48,
                        )
                    ),
                    detail=f"tool_calls={len(cont_response.tool_calls or [])}",
                    level=(
                        logging.DEBUG if cont_response.success else logging.WARNING
                    ),
                )
                safe_call(self._hooks, "after_provider", cont_response)
                metadata["stages"].append(f"provider_continuation_{round_num + 1}")
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"provider_continuation_{round_num + 1}: {exc}")
                break

            for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                usage[k] += int(cont_response.usage.get(k, 0))
            if cont_response.metadata.get("finish_reason"):
                accumulated_finish_reasons.append(cont_response.metadata["finish_reason"])
            provider_usage_reported = provider_usage_reported or any(
                int(cont_response.usage.get(k, 0) or 0) > 0
                for k in ("prompt_tokens", "completion_tokens", "total_tokens")
            )
            retry_count = max(
                retry_count, int(cont_response.metadata.get("ai_retry_count", 0) or 0)
            )
            fallback_used = fallback_used or bool(cont_response.metadata.get("fallback"))
            model_fallback_used = model_fallback_used or bool(
                cont_response.metadata.get("model_fallback")
            )
            fallback_to_model = (
                str(cont_response.metadata.get("fallback_to_model") or "")
                or fallback_to_model
            )
            cont_metadata = cont_response.metadata or {}
            if cont_metadata.get("model_fallback") or cont_metadata.get("fallback"):
                logger.info(
                    "AI_CONTINUATION_FALLBACK id=%s round=%d kind=%s from=%s/%s "
                    "to=%s/%s",
                    rid or "-", round_num + 2,
                    "model" if cont_metadata.get("model_fallback") else "provider",
                    cont_metadata.get("fallback_from") or "-",
                    cont_metadata.get("fallback_from_model") or "-",
                    cont_metadata.get("fallback_to")
                    or cont_response.provider_name or "-",
                    fallback_to_model or "-",
                )
            # A continuation-only defect (a provider that served the first
            # round but refuses the assistant-tool-call / tool-result turn)
            # is invisible to ordinary model availability. The probe is
            # bounded, single-flight, off the response path, and its result
            # never feeds routing — this request's outcome is already decided
            # by cont_response.
            schedule_continuation_diagnostic(
                self._provider_manager, cont_response, request_id=rid,
            )
            if not cont_response.success:
                failure_type = _provider_failure_type(cont_response)

            response = cont_response
            messages = continuation_messages
            last_round_executed = False
            if verbatim_read_pending is not None:
                if cont_response.tool_calls:
                    # The model continued the request, so the read was a
                    # PREREQUISITE (e.g. task_list -> task_transition) and its
                    # result must not replace the final answer.
                    verbatim_read_pending = None
                else:
                    # The continuation did not continue the request: the read
                    # tool result IS the answer and reaches the owner exactly
                    # as the tool produced it (anti-paraphrase guarantee).
                    # A failed continuation must not discard a completed read:
                    # the tool result is a real success, so delivery succeeds.
                    response = replace(
                        cont_response, tool_calls=[], text=verbatim_read_pending,
                        success=True,
                    )
                    if not cont_response.success:
                        metadata["verbatim_read_recovered_from_continuation_failure"] = True
                    logger.debug(
                        "AI_EXEC_TRACE id=%s stage=verbatim_tool_result_delivered",
                        rid or "-",
                    )
                    verbatim_read_pending = None
                    break

        # ── Tool-round exhaustion: pending tool calls are NEVER silently dropped ──
        # The round limit bounds PROVIDER continuation rounds, not the current
        # round's executable calls. When the loop terminates on a fresh
        # continuation response whose tool calls were never dispatched, those
        # calls are executed ONCE here through the same ToolExecutor — no
        # additional provider round is issued, so the loop still cannot grow
        # without bound. Calls that already executed in the final round are
        # never re-executed, and calls are never re-run after a failed round.
        if response.tool_calls:
            pending_names = [tc.get("name", "") for tc in response.tool_calls]
            logger.info(
                "AI_TOOL_ROUND_LIMIT id=%s limit=%d rounds_executed=%d pending=%d "
                "tools=%s last_round_executed=%s",
                rid or "-", MAX_TOOL_ROUNDS, tool_rounds_executed,
                len(response.tool_calls), pending_names, last_round_executed,
            )
            salvage_calls = list(response.tool_calls)
            if last_round_executed:
                # The final round's calls already ran; the loop ended on the
                # continuation outcome. Never re-execute them.
                response = replace(response, tool_calls=[])
                warnings.append(
                    "tool_round_limit_reached: final round tool call(s) already "
                    f"executed; no additional round started (MAX_TOOL_ROUNDS={MAX_TOOL_ROUNDS})"
                )
            elif round_execution_failed or self._tool_executor is None:
                # The calls just failed mid-execution, or no executor exists to
                # run them: either way they must NOT be salvaged (re-running a
                # failed/destructive call is never safe). They stay recorded
                # as pending for diagnostics only.
                rounds_exhausted = True
                metadata["tool_rounds_exhausted"] = True
                metadata["tool_rounds_executed"] = tool_rounds_executed
                metadata["pending_tool_calls"] = [
                    {"name": tc.get("name", ""), "id": tc.get("id", "")}
                    for tc in salvage_calls
                ]
                warnings.append(
                    f"tool_round_limit_reached: {len(salvage_calls)} pending tool call(s) "
                    f"after {tool_rounds_executed} round(s) (MAX_TOOL_ROUNDS={MAX_TOOL_ROUNDS})"
                )
            else:
                # A pending duplicate/history call at the round limit is never
                # executed again; deliver the completed history result instead.
                salvage_allowed: list[dict[str, Any]] = []
                salvage_suppressed: list[str] = []
                for tc in salvage_calls:
                    tool_name = str(tc.get("name", "") or "")
                    if tool_name in _HISTORY_AI_TOOLS:
                        key = self._history_call_key(tc)
                        if key in completed_history_keys:
                            salvage_suppressed.append("duplicate_completed")
                            continue
                        if history_calls_executed >= MAX_HISTORY_AI_TOOL_CALLS:
                            salvage_suppressed.append("history_call_cap")
                            continue
                        history_calls_executed += 1
                    salvage_allowed.append(tc)
                if salvage_suppressed:
                    metadata.setdefault("history_tool_calls_suppressed", 0)
                    metadata["history_tool_calls_suppressed"] += len(salvage_suppressed)
                    warnings.append(
                        "history_tool_call_suppressed_at_limit: "
                        + ",".join(sorted(set(salvage_suppressed)))
                    )
                if not salvage_allowed:
                    warnings.append(
                        "tool_round_limit_reached: pending history call(s) "
                        f"suppressed (MAX_TOOL_ROUNDS={MAX_TOOL_ROUNDS})"
                    )
                    if completed_history_text:
                        response = replace(
                            response, tool_calls=[], text=completed_history_text,
                            success=True,
                        )
                    else:
                        response = replace(response, tool_calls=[])
                    salvage_allowed = []
                    salvage_calls = []
                else:
                    salvage_calls = salvage_allowed
                salvage_executed = False
                try:
                    if not salvage_calls:
                        raise _SkipSalvage()
                    _stage("TOOL_EXECUTION")
                    logger.info(
                        "AI_TOOL_PENDING_EXEC_START id=%s tools=%s rounds_executed=%d limit=%d",
                        rid or "-", pending_names, tool_rounds_executed, MAX_TOOL_ROUNDS,
                    )
                    per_request_ctx = self._build_tool_context(
                        request,
                        provider=response.provider_name or provider_name,
                        model=self._response_model(response, request),
                    )
                    salvage_results = await self._tool_executor.execute_calls(
                        salvage_calls,
                        owner_id=request.owner_id,
                        session_id=request.session_id,
                        status_callback=status_callback,
                        context_override=per_request_ctx,
                        round_no=tool_rounds_executed + 1,
                    )
                    salvage_executed = True
                    for er in salvage_results:
                        all_tool_results.append(er.as_dict())
                        if er.needs_confirmation:
                            continue
                        marker = sym.OP_SAVE if er.success else sym.STATE_FAILED
                        detail = er.message or er.error or "no message"
                        try:
                            self._conversation.add_tool_result(
                                owner_id=request.owner_id,
                                tool_name=er.tool_name,
                                result=f"{marker} {detail}",
                                chat_id=conversation_chat_id,
                            )
                        except Exception as exc:  # noqa: BLE001
                            # Executed, but not recorded: a distinct state from
                            # "never executed", and never a re-execution.
                            tool_result_recording_failed = True
                            warnings.append(
                                f"tool_history_at_limit: {type(exc).__name__}"
                            )
                        tool_events.emit(
                            "AI_TOOL_RESULT_RETURNED",
                            request_id=rid,
                            round_no=tool_rounds_executed + 1,
                            tool=er.tool_name,
                            status=(
                                "confirmation_required" if er.needs_confirmation
                                else ("success" if er.success else "failed")
                            ),
                            elapsed_ms=er.latency_ms,
                            error=tool_events.error_class(er.error),
                            detail="at_round_limit=True",
                            level=(
                                logging.DEBUG if er.success else logging.WARNING
                            ),
                        )
                    metadata["tool_results"] = all_tool_results
                    metadata["stages"].append("pending_tool_execution_at_limit")
                    metadata["pending_calls_executed_at_limit"] = True
                    if tool_result_recording_failed:
                        metadata["tool_result_recording_failed"] = True
                    # Permission-gated salvage: turn the blocked call into a
                    # pending owner approval instead of claiming it ran.
                    salvage_confirmation = self._gate_confirmation_results(
                        request, salvage_calls, salvage_results,
                    )
                    if salvage_confirmation is not None:
                        metadata["confirmation_pending"] = True
                        response = replace(
                            response, tool_calls=[], text=salvage_confirmation,
                        )
                    else:
                        # Keep the continuation's own text if the model
                        # produced one; the real-result fallback below fills
                        # the summary only when the response has no text.
                        response = replace(response, tool_calls=[])
                        warnings.append(
                            f"tool_round_limit_reached: {len(salvage_calls)} pending tool call(s) "
                            f"executed without an additional round (MAX_TOOL_ROUNDS={MAX_TOOL_ROUNDS})"
                        )
                    logger.info(
                        "AI_TOOL_PENDING_EXEC_END id=%s executed=%d rounds_executed=%d limit=%d",
                        rid or "-", len(salvage_results), tool_rounds_executed, MAX_TOOL_ROUNDS,
                    )
                except _SkipSalvage:
                    pass
                except Exception as exc:  # noqa: BLE001
                    warnings.append(f"pending_tool_execution_at_limit: {exc}")
                    if salvage_executed:
                        # They RAN. Claiming "not executed" here is exactly the
                        # misclassification this handler must never produce: no
                        # re-execution, no round-limit claim, real results kept.
                        tool_result_recording_failed = True
                        metadata["tool_result_recording_failed"] = True
                        metadata["pending_calls_executed_at_limit"] = True
                        metadata["tool_results"] = all_tool_results
                        response = replace(response, tool_calls=[])
                    else:
                        rounds_exhausted = True
                        metadata["tool_rounds_exhausted"] = True
                        metadata["tool_rounds_executed"] = tool_rounds_executed
                        metadata["pending_tool_calls"] = [
                            {"name": tc.get("name", ""), "id": tc.get("id", "")}
                            for tc in salvage_calls
                        ]
                        warnings.append(
                            f"tool_round_limit_reached: {len(salvage_calls)} pending tool call(s) "
                            f"after {tool_rounds_executed} round(s) (MAX_TOOL_ROUNDS={MAX_TOOL_ROUNDS})"
                        )
                    logger.warning(
                        "AI_TOOL_PENDING_EXEC_FAILED id=%s executed=%s error=%s",
                        rid or "-", salvage_executed, exc,
                    )

        logger.debug(
            "AI_TOOL_LOOP_END id=%s rounds_executed=%d limit=%d disposition=%s",
            rid or "-", tool_rounds_executed, MAX_TOOL_ROUNDS,
            (
                "executed_at_limit"
                if metadata.get("pending_calls_executed_at_limit")
                else ("skipped_round_limit" if rounds_exhausted else "completed")
            ),
        )

        if accumulated_finish_reasons:
            metadata["continuation_finish_reasons"] = accumulated_finish_reasons

        if verbatim_read_pending is not None and not response.text:
            # Every continuation attempt failed or returned no text: the
            # authoritative read result still reaches the owner verbatim.
            response = replace(response, text=verbatim_read_pending, success=True)
            verbatim_read_pending = None

        # ── Real-result response: never fabricate success ──
        # If tools executed but no final text was produced (the structured
        # path, or a continuation round that returned empty), build the
        # response from the ACTUAL tool results. A completed history result is
        # preferred over a later failed provider round.
        if all_tool_results and not response.text:
            history_only = completed_history_text and all(
                r.get("tool_name") in _HISTORY_AI_TOOLS for r in all_tool_results
            )
            summary = (
                completed_history_text if history_only
                else self._summarize_tool_results(all_tool_results)
            )
            if summary:
                response = replace(
                    response, text=summary,
                    success=True if history_only else response.success,
                )

        # ── Stage 5: Conversation Update ──
        try:
            async with ai_latency.stage("conversation_update"):
                if response.success and response.text:
                    self._conversation.add_assistant_message(
                        owner_id=request.owner_id,
                        content=response.text,
                        chat_id=conversation_chat_id,
                    )
            metadata["stages"].append("conversation_update")
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"conversation_update: {exc}")

        # ── Stage 6: Result ──
        latency = time.perf_counter() - start
        prompt_tokens = usage["prompt_tokens"]
        completion_tokens = usage["completion_tokens"]
        total_tokens = usage["total_tokens"]
        if prompt_tokens == 0 and completion_tokens == 0 and total_tokens == 0:
            # Providers that omit usage: fall back to the prompt estimate —
            # but ONLY for a successful request. A failed request consumed
            # nothing, so its token fields stay 0 and telemetry reports
            # "unavailable" instead of dressing an estimate up as usage.
            if response.success:
                prompt_tokens = prompt_package.estimated_tokens.estimated_input_tokens
                total_tokens = prompt_tokens + completion_tokens
        elif total_tokens == 0:
            total_tokens = prompt_tokens + completion_tokens
        elif total_tokens < prompt_tokens + completion_tokens:
            total_tokens = prompt_tokens + completion_tokens
        prompt_chars = prompt_package.estimated_tokens.prompt_size_chars

        if not response.success and response.text:
            errors.append(response.text)

        # ── Empty-response / finish-state classification ──
        # The final result must distinguish every meaningful outcome so the
        # Telegram UI never masks a real condition behind "AI returned no
        # response."
        finish_reason = (
            (response.metadata or {}).get("finish_reason", "")
            or (accumulated_finish_reasons[-1] if accumulated_finish_reasons else "")
        )
        if not response.success:
            finish_state = "provider_failure"
        elif rounds_exhausted:
            finish_state = "tool_rounds_exhausted"
        elif response.text:
            finish_state = "text"
        elif response.tool_calls:
            finish_state = "tool_only"
        elif _is_blocked_finish(finish_reason):
            finish_state = "provider_blocked"
        elif _is_truncated_finish(finish_reason):
            finish_state = "token_truncated"
        else:
            finish_state = "empty"
        metadata["finish_state"] = finish_state
        metadata["finish_reason"] = finish_reason
        # ── Normalized execution-telemetry facts (single source of truth) ──
        # The telemetry store reads ONLY these keys; every user-facing AI
        # surface (Overview/Details/Usage/Health panels, compact chat line)
        # renders from the normalized record, never from provider internals.
        if provider_usage_reported:
            metadata["token_source"] = "actual"
        elif prompt_tokens > 0 or completion_tokens > 0:
            metadata["token_source"] = "estimated"
        else:
            metadata["token_source"] = "unavailable"
        metadata["retry_count"] = retry_count
        metadata["fallback_used"] = fallback_used
        metadata["model_fallback_used"] = model_fallback_used
        if fallback_to_model:
            metadata["fallback_to_model"] = fallback_to_model
        metadata["provider_call_count"] = provider_call_count
        metadata["provider_elapsed_s"] = round(provider_total_elapsed, 3)
        metadata["provider_failure_type"] = failure_type
        response_metadata = response.metadata or {}
        metadata["fallback_exhausted"] = bool(response_metadata.get("fallback_exhausted"))
        if isinstance(response_metadata.get("provider_matrix"), list):
            metadata["provider_matrix_size"] = len(response_metadata["provider_matrix"])
        metadata["tool_call_count"] = len(all_tool_results)
        metadata["context_tokens"] = prompt_tokens
        if failure_type:
            metadata["failure_type"] = failure_type

        if all_tool_results:
            tool_errors = [r for r in all_tool_results if not r.get("success")]
            if tool_errors:
                for te in tool_errors:
                    err_type = te.get("error", "")
                    if err_type and err_type != "max_tools_exceeded":
                        warnings.append(f"tool_{te.get('tool_name', '?')}: {err_type}")

        result = EngineResult(
            success=bool(response.success),
            provider=response.provider_name or provider_name,
            # The model that ACTUALLY served: providers stamp the resolved
            # model into response metadata — authoritative even when a
            # fallback provider answered instead of the active one.
            model=(
                str((response.metadata or {}).get("model") or "")
                or self._provider_manager.get_active().config.model
                or response.provider_name
                or provider_name
            ),
            latency=latency,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            response=response.text if response.success else "",
            warnings=warnings,
            errors=errors,
            metadata=metadata,
        )

        # The final serving (provider, model) is reported ONLY for a served
        # response: a failed candidate is itemized by AI_FALLBACK_START /
        # AI_PROVIDER_FAILURE and is never presented as the answer's model.
        logger.info(
            "AI_RESULT id=%s success=%s provider=%s model=%s finish_state=%s "
            "model_fallback=%s provider_fallback=%s fallback_to_model=%s "
            "candidates_attempted=%s failure_type=%s latency_s=%.3f",
            rid or "-",
            result.success,
            (result.provider or "-") if result.success else "-",
            (result.model or "-") if result.success else "-",
            finish_state,
            model_fallback_used,
            fallback_used,
            fallback_to_model or "-",
            (result.metadata or {}).get("candidates_attempted", "-"),
            failure_type or "-",
            latency,
        )

        ai_latency.set_meta(
            provider=result.provider or None,
            model=result.model or None,
            provider_calls=provider_call_count,
            provider_retries=retry_count,
            tool_calls=len(all_tool_results),
            finish_state=finish_state,
            failure_type=failure_type or None,
        )

        safe_call(self._hooks, "after_response", result)

        self._metrics.record(
            success=result.success,
            provider=result.provider,
            owner_id=request.owner_id,
            latency=latency,
            prompt_chars=prompt_chars,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            error="" if result.success else (errors[-1] if errors else "provider_failed"),
        )

        record = None
        try:
            record = telemetry.record_execution(result, request.owner_id)
        except Exception:  # noqa: BLE001
            logger.debug("AI telemetry record failed", exc_info=True)
        self._persist_usage(record, request.session_id)

        return result

    # ── internal ──

    def _persist_usage(self, record: Any, session_id: str = "") -> None:
        """Persist the normalized execution record exactly once, off the loop.

        Mirrors the message/tool-history persistence convention
        (``persistence.schedule_audit``): the async recorder runs the sync
        repository writes in a bounded worker thread with a bounded timeout
        and a bounded number of in-flight records, and failures are logged —
        never raised, never affecting the AI response or telemetry.
        """
        if record is None:
            return
        try:
            # Only schedule where an event loop is actually running (the
            # normal dispatch path). Direct sync callers of the internal
            # result builders skip persistence rather than leak a task.
            asyncio.get_running_loop()
        except RuntimeError:
            return
        try:
            from backend.ai import persistence
            from backend.ai.database.usage_recorder import record_usage
            persistence.schedule_audit(
                lambda: record_usage(record, session_id=session_id),
                name="ai:persist-usage",
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("AI usage persistence schedule failed: %r", exc)

    @staticmethod
    def _response_model(response: ProviderResponse, request: AIRequest) -> str:
        """The model that produced this response (correlation only)."""
        metadata = response.metadata or {}
        return str(metadata.get("model") or getattr(request, "model", "") or "")

    def _build_tool_context(
        self,
        request: AIRequest,
        *,
        provider: str = "",
        model: str = "",
    ) -> ToolContext:
        """Build a per-request ToolContext from the executor's base context.

        Enriches the base context's ``extra`` dict with ``chat_id`` and
        ``reply_msg`` from the current AIRequest so tools (save, delete,
        etc.) can operate on the correct chat and replied-to message. The
        provider/model labels ride along so every tool-lifecycle event can
        name them without the executor knowing about providers.
        """
        base = self._tool_executor._context
        extra: dict[str, Any] = dict(base.extra) if base.extra else {}
        # Make the registry's tool metadata available even when a provider
        # returns a prose response that is later converted into an action.
        extra["chat_id"] = request.chat_id
        extra["request_message_id"] = request.message_id
        # The owner's own request text. Tools use it to prove that a literal
        # Telegram reference (message ID or link) came from the owner rather
        # than from model output — see task_contract's provenance rule.
        extra["request_text"] = request.user_message
        extra["request_id"] = request.request_id
        extra["provider_name"] = provider
        extra["model_name"] = model
        # The SAME language snapshot the prompt used: raw global preference for
        # the History tools' own precedence, plus the resolved decision.
        extra["global_language"] = (
            request.metadata.get("global_language") or language_ai.DEFAULT_CODE
        )
        extra["language_decision"] = request.metadata.get("language_decision")
        # Per-request proactive consent, proved from the OWNER'S message by the
        # ONE shared detector. Tools (create_task) read this instead of
        # re-deciding authorization — never stored, never a global mode.
        extra["proactive_authorized"] = has_proactive_authorization(request.user_message)
        # The caller's wall-clock envelope for this request. Long-running tools
        # derive their internal budget from it, so no second, contradictable
        # timeout constant exists in the tool layer.
        extra["request_timeout_s"] = request.timeout_s
        # Capability tools must use the manager owned by this live Engine.
        # Looking up the process-global engine from inside a tool can route a
        # request through a stale/unconfigured provider mesh.
        extra["provider_manager"] = self._provider_manager
        if request.reply_context and request.reply_context.exists:
            extra["reply_msg"] = {
                "message_id": request.reply_context.message_id,
                "sender_id": request.reply_context.sender_id,
                "sender_name": request.reply_context.sender_name,
                "chat_id": request.reply_context.chat_id,
                "chat_title": request.reply_context.chat_title,
                "media_type": request.reply_context.media_type,
                "text_preview": request.reply_context.text_preview,
                "timestamp": request.reply_context.timestamp,
            }
        return ToolContext(
            telegram=base.telegram,
            owner_id=request.owner_id,
            tz_str=request.timezone or base.tz_str,
            client=base.client,
            extra=extra,
        )
    def _gate_confirmation_results(
        self,
        request: AIRequest,
        tool_calls: list[dict[str, Any]],
        exec_results: list["ToolExecutionResult"],
    ) -> str | None:
        """Turn needs_confirmation results into a bounded pending approval.

        Called after every tool-execution batch. Returns the deterministic
        confirmation-request text when at least one result was blocked by
        the permission gate, else None. Only the FIRST blocked call is
        stored — the store holds exactly one bounded pending confirmation
        per (owner, chat), and an existing pending action is never silently
        overwritten; additional blocked calls must be re-requested after
        the first is approved or expires.
        """
        blocked = [
            (call, er)
            for call, er in zip(tool_calls, exec_results, strict=False)
            if er.needs_confirmation
        ]
        if not blocked:
            return None
        call, first = blocked[0]
        tool_name = str(call.get("name") or first.tool_name or "")
        raw_arguments = call.get("arguments")
        arguments = raw_arguments if isinstance(raw_arguments, dict) else {}
        pending = self._confirmation_store.create(
            request.owner_id,
            request.chat_id,
            request.session_id,
            tool_name,
            dict(arguments),
        )
        extra_blocked = len(blocked) - 1
        if pending is None:
            text = CONFIRMATION_ALREADY_PENDING_TEXT
        else:
            text = confirmation_request_text(tool_name, arguments)
            if extra_blocked:
                text = (
                    f"{text}\n\n{sym.STATE_WARNING} {extra_blocked} additional owner-only "
                    "action(s) were requested at the same time and were NOT "
                    "scheduled — approve the action above first, then ask again."
                )
        logger.info(
            "AI_CONFIRMATION_PENDING id=%s owner=%d chat=%s tool=%s stored=%s extra=%d",
            getattr(request, "request_id", "") or "-",
            request.owner_id, request.chat_id, tool_name,
            pending is not None, extra_blocked,
        )
        tool_events.emit(
            "AI_TOOL_CONFIRMATION_REQUIRED",
            request_id=getattr(request, "request_id", "") or "",
            round_no=1,
            tool=tool_name,
            status="pending_owner_approval" if pending is not None else "already_pending",
            detail=(
                f"stored={pending is not None} extra_blocked={extra_blocked} "
                f"args={tool_events.arg_shape(arguments)}"
            ),
        )
        return text

    async def _try_consume_confirmation(
        self,
        request: AIRequest,
        rid: str,
        status_callback: Callable[[str], Awaitable[None]] | None,
        start: float,
        metadata: dict[str, Any],
    ) -> EngineResult | None:
        """Consume an explicit owner confirmation and re-issue the stored call.

        Runs BEFORE any provider round and ONLY for an exact explicit
        confirmation reply. The reply never re-interprets anything: it may
        only consume a server-created pending action whose tool name and
        arguments are frozen at creation time. Returns a deterministic
        EngineResult when the message consumed (or found expired) a pending
        confirmation; returns None otherwise so normal flow continues — a
        conversational "yes" with nothing pending stays conversational.
        """
        message = (request.user_message or "").strip()
        if not is_explicit_confirmation(message):
            return None

        entry, expired = self._confirmation_store.take(request.owner_id, request.chat_id)
        if entry is None:
            if expired:
                logger.info(
                    "AI_CONFIRMATION_EXPIRED id=%s owner=%d chat=%s",
                    rid or "-", request.owner_id, request.chat_id,
                )
                text = _expired_text()
                return self._build_fast_path_result(
                    request, rid, start, metadata, success=True, text=text,
                    action="confirmation", kind="expired", target="",
                )
            return None

        logger.info(
            "AI_CONFIRMATION_CONSUMED id=%s owner=%d chat=%s tool=%s confirm=%s",
            rid or "-", request.owner_id, request.chat_id,
            entry.tool_name, entry.confirmation_id,
        )
        # Rebuild the call EXCLUSIVELY from the frozen pending record. The
        # confirmation message contributed nothing but intent.
        call = {"name": entry.tool_name, "arguments": dict(entry.arguments)}
        per_request_ctx = self._build_tool_context(request)
        try:
            er = await self._tool_executor.execute_confirmed(
                call,
                owner_id=request.owner_id,
                session_id=request.session_id,
                status_callback=status_callback,
                context_override=per_request_ctx,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "AI_CONFIRMATION_EXEC_FAILED id=%s tool=%s error=%s",
                rid or "-", entry.tool_name, exc,
            )
            text = f"{sym.STATE_FAILED} The confirmed action could not be executed: {exc}"
            return self._build_fast_path_result(
                request, rid, start, metadata, success=True, text=text,
                action=entry.tool_name, kind="confirmed_error", target="",
            )

        result_dict = er.as_dict()
        metadata["tool_results"] = [result_dict]
        metadata["confirmation_consumed"] = True
        marker = sym.OP_SAVE if er.success else sym.STATE_FAILED
        detail = er.message or er.error or "no message"
        self._conversation.add_tool_result(
            owner_id=request.owner_id,
            tool_name=er.tool_name,
            result=f"{marker} {detail}",
            chat_id=int(request.chat_id or 0),
        )
        self._conversation.add_assistant_message(
            owner_id=request.owner_id,
            content=detail,
            chat_id=int(request.chat_id or 0),
        )
        logger.info(
            "AI_CONFIRMATION_RESULT id=%s tool=%s success=%s",
            rid or "-", er.tool_name, er.success,
        )
        return self._build_fast_path_result(
            request, rid, start, metadata, success=True, text=detail,
            action=er.tool_name, kind="confirmed", target="",
        )

    def _telegram_source(self) -> Any:
        """The Telegram source the media boundary reads through (facade first)."""
        executor = self._tool_executor
        base = getattr(executor, "_context", None) if executor is not None else None
        return getattr(base, "telegram", None) or getattr(base, "client", None)

    def _media_target(self, request: AIRequest) -> tuple[Any, Any] | None:
        """The media message this request is deterministically about, or None.

        Only the runtime's OWN identifiers are consulted, in this fixed order:
        the replied-to message (the owner addressed it explicitly), then the
        triggering message itself. Nothing else can select a media target — no
        recency, no sender, no caption or text matching and no history search —
        so a model can never choose which Telegram media is processed. A media
        type this boundary cannot transfer (WebPage/Contact/Poll/Location/
        Unknown) never resolves, so those requests keep their existing
        conversational behavior exactly.
        """
        # Imported lazily: the media services import ``backend.ai.media``
        # (the single classifier), whose package initializer loads this
        # module, so a module-level import here would close an import cycle.
        from backend.services import media_service

        replied = request.reply_context
        if replied is not None and replied.exists and media_service.is_downloadable(replied.media_type):
            chat_id = replied.chat_id or request.chat_id
            if chat_id and replied.message_id:
                return chat_id, replied.message_id
        if media_service.is_downloadable(request.request_media_type):
            if request.chat_id and request.message_id:
                return request.chat_id, request.message_id
        return None

    async def _try_media_analysis(
        self,
        request: AIRequest,
        rid: str,
        status_callback: Callable[[str], Awaitable[None]] | None,
        start: float,
        metadata: dict[str, Any],
    ) -> EngineResult | None:
        """Answer an owner media request through the controlled media boundary.

        Runs BEFORE any prompt/context construction: the answer comes from
        ``services/media_ai_service``'s own two-input message
        list (the owner's authored request + the normalized media text), so no
        reply context, Telegram window, AI session history or memory can reach
        the model for a media request.
        """
        from backend.services import media_ai_service
        from backend.services.media_service import (
            MEDIA_FAILURE_TYPE,
            MEDIA_STAGE_ANALYSIS,
            MEDIA_STAGE_SOURCE,
            MediaError,
            bounded_reason,
        )

        replied_media = (
            getattr(getattr(request, "reply_context", None), "media_type", "") or "-"
        )
        request_media = getattr(request, "request_media_type", "") or "-"

        target = self._media_target(request)
        if target is None:
            # "This request never entered the media path" must be a POSITIVE
            # trace — an absent trace is not evidence. Only classifier labels
            # travel here: never a chat id, a message id or any content.
            logger.debug(
                "AI_EXEC_TRACE request_id=%s stage=media_route_skipped "
                "replied_media=%s request_media=%s",
                rid or "-", replied_media, request_media,
            )
            return None

        source = self._telegram_source()
        if source is None:
            metadata["failure_type"] = MEDIA_FAILURE_TYPE
            metadata["media_failure_stage"] = MEDIA_STAGE_SOURCE
            metadata["media_failure_reason"] = "no Telegram connection is available"
            logger.warning(
                "AI_EXEC_TRACE request_id=%s stage=media_failed media_stage=%s "
                "error=no_telegram_source reason=%s",
                rid or "-", MEDIA_STAGE_SOURCE, metadata["media_failure_reason"],
            )
            return self._build_fast_path_result(
                request, rid, start, metadata, success=False,
                text=f"{sym.STATE_FAILED} I can't read this media: no Telegram connection is available.",
                action="media_analysis", kind="executable", target="media",
            )

        try:
            from backend.ai import diagnostics as ai_diag
            ai_diag.set_stage(rid, "MEDIA_ANALYSIS")
        except Exception:  # noqa: BLE001 — diagnostics never break a request
            pass
        if status_callback is not None:
            try:
                await status_callback(f"{sym.MEDIA_DOCUMENT} Reading media...")
            except Exception as exc:
                logger.debug("Dispatcher: media status callback failed: %s", exc)
        logger.debug(
            "AI_EXEC_TRACE request_id=%s stage=media_request target=%s "
            "replied_media=%s request_media=%s",
            rid or "-",
            "replied" if (request.reply_context and request.reply_context.exists) else "attached",
            replied_media, request_media,
        )

        try:
            answer = await media_ai_service.answer_media_request(
                source,
                request.owner_id,
                chat_id=target[0],
                message_id=target[1],
                request_text=request.user_message,
                provider_manager=self._provider_manager,
                request_id=rid,
                timeout_s=request.timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except MediaError as exc:
            # The media path keeps its OWN failure identity: the stage the failure
            # happened in plus its bounded, already-sanitized reason. Without it the
            # owner-facing notice could only collapse into a generic provider
            # sentence, and the leg that actually failed would be lost.
            media_stage = getattr(exc, "stage", "") or MEDIA_STAGE_ANALYSIS
            reason = bounded_reason(exc)
            metadata["failure_type"] = MEDIA_FAILURE_TYPE
            metadata["media_failure_stage"] = media_stage
            metadata["media_failure_reason"] = reason
            logger.warning(
                "AI_EXEC_TRACE request_id=%s stage=media_failed media_stage=%s "
                "error=%s reason=%s",
                rid or "-", media_stage, type(exc).__name__, reason,
            )
            return self._build_fast_path_result(
                request, rid, start, metadata, success=False,
                text=f"{sym.STATE_FAILED} Media processing failed: {reason}",
                action="media_analysis", kind="executable", target="media",
            )
        except Exception as exc:  # noqa: BLE001 — the media route keeps its identity
            # An unexpected exception used to escape to the handler's generic
            # catch-all and reach the owner as an unavailable PROVIDER — the same
            # collapse as the MediaError case above. The route stays a media
            # failure: only the class name travels to the owner, the bounded
            # detail stays in the log.
            reason = type(exc).__name__
            metadata["failure_type"] = MEDIA_FAILURE_TYPE
            metadata["media_failure_stage"] = MEDIA_STAGE_ANALYSIS
            metadata["media_failure_reason"] = reason
            logger.warning(
                "AI_EXEC_TRACE request_id=%s stage=media_failed media_stage=%s "
                "error=%s reason=%s",
                rid or "-", MEDIA_STAGE_ANALYSIS, reason, bounded_reason(exc),
            )
            return self._build_fast_path_result(
                request, rid, start, metadata, success=False,
                text=f"{sym.STATE_FAILED} Media processing failed: {reason}",
                action="media_analysis", kind="executable", target="media",
            )

        try:
            from backend.ai import diagnostics as ai_diag
            ai_diag.mark_success("MEDIA_ANALYSIS")
        except Exception:  # noqa: BLE001
            pass
        metadata["media_status"] = answer.status
        logger.debug(
            "AI_EXEC_TRACE request_id=%s stage=media_completed status=%s chars=%d",
            rid or "-", answer.status or "-", len(answer.text or ""),
        )
        return self._build_fast_path_result(
            request, rid, start, metadata, success=True, text=answer.text,
            action="media_analysis", kind="executable", target="media",
            provider=answer.provider or "local",
            model=answer.model or "deterministic",
            fallback_used=answer.fallback_used,
        )

    def _build_fast_path_result(
        self,
        request: AIRequest,
        rid: str,
        start: float,
        metadata: dict[str, Any],
        *,
        success: bool,
        text: str,
        action: str,
        kind: str,
        target: str,
        provider: str = "local",
        model: str = "deterministic",
        fallback_used: bool = False,
    ) -> EngineResult:
        """Build the EngineResult for a locally-resolved, non-provider intent."""
        latency = time.perf_counter() - start
        meta = dict(metadata)
        meta["finish_state"] = "local_boundary"
        meta["token_source"] = "unavailable"
        meta["retry_count"] = 0
        meta["fallback_used"] = fallback_used
        meta["tool_call_count"] = len(meta.get("tool_results") or [])
        meta["context_tokens"] = 0
        # Same shape as the provider structured-action path so diagnostics
        # and tests read a consistent ai_action object.
        meta["ai_action"] = {"action": action, "kind": kind, "target": target}
        logger.debug(
            "AI_EXEC_TRACE request_id=%s stage=telegram_response success=%s",
            rid or "-", success,
        )
        result = EngineResult(
            success=success,
            provider=provider,
            model=model,
            latency=latency,
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            response=text if success else "",
            warnings=[],
            errors=[] if success else [text],
            metadata=meta,
        )
        safe_call(self._hooks, "after_response", result)
        self._metrics.record(
            success=success,
            provider=provider,
            owner_id=request.owner_id,
            latency=latency,
            prompt_chars=len(request.user_message or ""),
            prompt_tokens=0,
            completion_tokens=0,
            error="" if success else text,
        )
        record = None
        try:
            record = telemetry.record_execution(result, request.owner_id)
        except Exception:  # noqa: BLE001
            logger.debug("AI telemetry record failed", exc_info=True)
        self._persist_usage(record, request.session_id)
        return result

    def _apply_structured_action(
        self,
        response: ProviderResponse,
        request: AIRequest,
        rid: str = "",
    ) -> ProviderResponse:
        """Bridge the model's structured JSON output into the existing executor.

        When the provider did not emit a native tool call, its own JSON action
        object is parsed, validated locally, and resolved into concrete tool
        calls for the SAME ToolExecutor. The owner's raw message is never
        re-read here: local code validates what the AI proposed, it does not
        decide what the owner meant. Clarification / rejection outcomes become
        a deterministic text response.
        """
        text = (response.text or "").strip()
        if not text:
            return response

        logger.debug("AI_ACTION_PARSE_START id=%s", rid or "-")

        # The MODEL's structured output is the only input here. There is no
        # deterministic pre-pass over the owner's message: local code validates
        # and resolves what the AI already proposed, and never decides intent.
        result = parse_action_text(text)

        if result.kind == "conversational":
            logger.debug(
                "AI_ACTION_PARSE_RESULT id=%s action=none reason=no_action "
                "text_len=%d has_json=%s",
                rid or "-", len(text), "{" in text,
            )
            return response
        logger.debug(
            "AI_ACTION_PARSE_RESULT id=%s action=%s count=%s",
            rid or "-",
            result.action or result.kind,
            result.count if result.count is not None else "",
        )

        meta = dict(response.metadata or {})
        meta["ai_action"] = result.action
        meta["ai_action_kind"] = result.kind
        meta["ai_action_target"] = result.target

        if result.kind == "clarify":
            logger.debug("AI_ACTION_VALIDATION id=%s result=clarify", rid or "-")
            message = result.reason or "Could you clarify what you'd like me to do?"
            return replace(response, text=message, metadata=meta)

        if result.kind == "invalid":
            tool_events.emit(
                "AI_TOOL_CALL_VALIDATION_FAILED",
                request_id=rid,
                round_no=1,
                tool=str(result.action or ""),
                status="rejected",
                error=tool_events.error_class(result.error),
                detail="structured action rejected by local validation",
                level=logging.WARNING,
            )
            return replace(response, text=f"{sym.STATE_FAILED} {result.error}", metadata=meta)

        if result.kind == "unsupported":
            tool_events.emit(
                "AI_TOOL_CALL_VALIDATION_FAILED",
                request_id=rid,
                round_no=1,
                tool=str(result.action or ""),
                status="unsupported",
                error="unsupported_action",
                level=logging.WARNING,
            )
            return replace(response, text=f"{sym.STATE_FAILED} Unsupported action: {result.action}", metadata=meta)

        logger.debug("AI_ACTION_VALIDATION id=%s result=ok action=%s", rid or "-", result.action)
        logger.debug(
            "AI_TARGET_RESOLUTION id=%s action=%s target=%s tools=%s",
            rid or "-", result.action, result.target,
            [tc.get("name") for tc in result.tool_calls],
        )
        return replace(response, tool_calls=list(result.tool_calls), text="", metadata=meta)

    @staticmethod
    def _history_call_key(call: dict[str, Any]) -> tuple[str, str]:
        """Canonical identity of one history-tool call for deduplication."""
        name = str(call.get("name", "") or "")
        arguments = call.get("arguments") or {}
        try:
            canonical = json.dumps(
                arguments, sort_keys=True, separators=(",", ":"),
                ensure_ascii=False, default=str,
            )
        except Exception:  # noqa: BLE001
            canonical = repr(arguments)
        return (name, canonical)

    @staticmethod
    def _has_redundant_search_call(
        tool_calls: list[dict[str, Any]],
        exec_results: list[Any],
        prior_results: set[str],
    ) -> bool:
        """Stop only an equivalent successful search, not normal synthesis."""
        if not exec_results or not all(
            er.success and er.tool_name == "web_search" for er in exec_results
        ):
            return False
        queries = [
            str((tc.get("arguments") or {}).get("query") or "").strip().casefold()
            for tc in tool_calls
        ]
        if not queries or any(not query for query in queries):
            return False
        return bool(prior_results.intersection(queries))

    @staticmethod
    def _read_results_authoritative(
        tool_calls: list[dict[str, Any]],
        exec_results: list["ToolExecutionResult"],
    ) -> bool:
        """True when the round executed only successful deterministic READ
        tools whose results must reach the user verbatim.

        The tool result is authoritative data, not a suggestion: for these
        tools the dispatcher skips the continuation provider round entirely
        so the model can never paraphrase, stylize, or replace the value.
        Any failure, any additional tool in the round, or any unknown tool
        keeps the normal continuation behavior.
        """
        if not tool_calls or not exec_results:
            return False
        if len(tool_calls) != len(exec_results):
            return False
        for call, er in zip(tool_calls, exec_results):
            if call.get("name") != er.tool_name:
                return False
            if er.tool_name not in _VERBATIM_READ_TOOLS:
                return False
            if not er.success:
                return False
        return True

    @staticmethod
    def _summarize_tool_results(results: list[dict[str, Any]]) -> str:
        """Build a concise response from the REAL tool results.

        A failure is reported verbatim; multiple successes are joined. READ
        tools that carry structured message data (``list_recent_messages``)
        render the actual messages so "review the last N messages" shows the
        real Telegram conversation rather than a bare count. This is the
        deterministic final answer for the structured-action path and the
        fallback when a continuation provider round returns no text.
        """
        if not results:
            return ""
        failures = [r for r in results if not r.get("success")]
        if failures:
            return failures[0].get("message") or "Action failed."

        rendered: list[str] = []
        for r in results:
            data = r.get("data") or {}
            msgs = data.get("messages")
            if isinstance(msgs, list) and msgs:
                rendered.append(Dispatcher._render_message_list(msgs))
            elif r.get("message"):
                rendered.append(r.get("message"))
        return "\n".join(rendered) if rendered else "Action completed."

    @staticmethod
    def _render_message_list(messages: list[dict[str, Any]]) -> str:
        """Render real Telegram messages as a compact, chronological list."""
        lines: list[str] = []
        for m in messages:
            sender = m.get("sender_name") or m.get("sender_username") or ""
            if not sender:
                sender = f"id{m.get('sender_id') or '?'}"
            text = (m.get("text") or "").strip().replace("\n", " ")
            if text:
                lines.append(f"[{m.get('id')}] {sender}: {text}")
            else:
                media = f" {sym.MEDIA_DOCUMENT}" if m.get("has_media") else ""
                lines.append(f"[{m.get('id')}] {sender}: (no text){media}")
        return "\n".join(lines)

    @staticmethod
    def _append_action_nudge(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Return ``messages`` with a format-enforcement user turn appended.

        Used by the bounded recovery retries (empty response and prose-with-no-
        action). The nudge asks for a structured tool call / JSON action but
        never bypasses validation — whatever the model returns is still parsed
        and validated locally before any tool executes.
        """
        return list(messages) + [{"role": "user", "content": _ENFORCE_ACTION_NUDGE}]

    def _build_tool_definitions(self) -> list[dict[str, Any]]:
        """Build native OpenAI-format tool definitions from the registry.

        The registry's ``list_schemas()`` returns a flat ``parameters``
        dict (param name → JSON-schema-ish descriptor) plus the tool-DECLARED
        requiredness. Providers need a full function-calling schema, so we
        wrap it as ``{"type": "object", "properties": {...}}`` and take the
        ``required`` list from the declaration. Requiredness is NEVER inferred
        from the absence of a ``default``: that heuristic advertised optional
        parameters (and the alternatives of an either/or contract) as
        mandatory for 40 of the 55 tools, contradicting the tools' own
        semantics and their prompt.
        """
        if not self._tool_registry or self._tool_registry.is_empty():
            return []

        definitions: list[dict[str, Any]] = []
        for schema in self._tool_registry.list_schemas():
            raw_params = schema.get("parameters") or {}
            if isinstance(raw_params, dict):
                if "properties" in raw_params:
                    properties = raw_params.get("properties") or {}
                    required = raw_params.get("required") or []
                else:
                    properties = raw_params
                    required = [
                        name for name in (schema.get("required") or [])
                        if name in properties
                    ]
            else:
                properties = {}
                required = []

            function_def: dict[str, Any] = {
                "name": schema["name"],
                "description": schema.get("description", ""),
                "parameters": {
                    "type": "object",
                    "properties": properties,
                },
            }
            if required:
                function_def["parameters"]["required"] = required
            definitions.append({"type": "function", "function": function_def})
        return definitions

    def _render_tool_schemas(self, schemas: list[dict[str, Any]]) -> str:
        """Render tool schemas into a compact text block for the prompt.

        Required parameters are marked with ``*`` from the SAME declared
        requiredness the native schemas carry, so the two representations of
        the tool contract cannot disagree. Parameter names, types and available
        descriptions are rendered for every tool, whatever the schema shape.
        """
        if not schemas:
            return ""
        lines = ["[Available Tools] (name* = required)"]
        for s in schemas:
            raw_params = s.get("parameters") or {}
            # ``list_schemas()`` returns a FLAT property map (param name ->
            # descriptor) plus the DECLARED requiredness; only a full JSON
            # schema carries a "properties" key. Reading "properties" alone
            # rendered no parameter at all for all 55 tools (0/55 measured),
            # so the model never saw the arguments of the tools it was asked to
            # call. Mirror ``_build_tool_definitions``: handle BOTH shapes.
            props: dict[str, Any] = {}
            if isinstance(raw_params, dict):
                if "properties" in raw_params:
                    raw_props = raw_params.get("properties")
                    props = raw_props if isinstance(raw_props, dict) else {}
                    required = set(raw_params.get("required") or [])
                else:
                    props = raw_params
                    required = set(s.get("required") or [])
            else:
                required = set()
            param_str = ""
            if props:
                parts = [
                    _render_param(pname, pinfo, pname in required)
                    for pname, pinfo in props.items()
                ]
                param_str = ", ".join(parts)
            level = s.get("permission_level", "")
            if level in ("admin_only", "confirmation_required"):
                safe_badge = "needs-confirm"
            elif level == "dangerous":
                safe_badge = "destructive-on-explicit-request"
            else:
                safe_badge = "safe"
            lines.append(
                f"  - {s['name']}({param_str}) — {s['description']} [{safe_badge}]"
            )
        return "\n".join(lines)

    def _build_messages(self, prompt_package: Any) -> list[dict[str, Any]]:
        """Convert a PromptPackage into a messages list for ProviderManager.chat()."""
        messages: list[dict[str, Any]] = []
        if prompt_package.system_prompt:
            messages.append({"role": "system", "content": prompt_package.system_prompt})
        if prompt_package.runtime_context:
            messages.append({"role": "system", "content": prompt_package.runtime_context})
        if prompt_package.conversation_context:
            messages.append({"role": "system", "content": prompt_package.conversation_context})
        if prompt_package.tool_context:
            messages.append({"role": "system", "content": prompt_package.tool_context})
        if prompt_package.user_input:
            messages.append({"role": "user", "content": prompt_package.user_input})
        return messages

    def _build_continuation_messages(
        self,
        original_messages: list[dict[str, Any]],
        response: ProviderResponse,
        exec_results: list[Any],
    ) -> list[dict[str, Any]]:
        messages = list(original_messages)

        assistant_content = response.text or ""
        assistant_msg: dict[str, Any] = {"role": "assistant", "content": assistant_content}
        if response.tool_calls:
            calls: list[dict[str, Any]] = []
            for tc in response.tool_calls:
                call: dict[str, Any] = {
                    "id": tc.get("id", ""),
                    "type": "function",
                    "function": {
                        "name": tc.get("name", ""),
                        "arguments": json.dumps(tc.get("arguments", {})),
                    },
                }
                signature = tc.get("thought_signature")
                if isinstance(signature, str) and signature:
                    # Provider-owned opaque state travels with the call that
                    # produced it; adapters that do not understand it drop it.
                    call["thought_signature"] = signature
                calls.append(call)
            assistant_msg["tool_calls"] = calls
        messages.append(assistant_msg)

        # EVERY assistant tool call gets exactly one tool response, in order:
        # a provider that receives an assistant turn with tool_calls whose
        # ids are not all answered can reject the continuation outright. The
        # executor already returns one result per call (including a bounded
        # failure for a call beyond MAX_TOOLS_PER_TURN); the index fallback
        # below keeps the protocol complete even if a result list is ever
        # shorter than the call list.
        results_by_index = {index: er for index, er in enumerate(exec_results)}
        for index, tc in enumerate(response.tool_calls):
            er = results_by_index.get(index)
            tool_name = tc.get("name", "") or (er.tool_name if er is not None else "")
            if er is not None:
                content = json.dumps({
                    "tool": tool_name,
                    "success": er.success,
                    "message": er.message,
                    "data": er.data,
                    "error": er.error,
                })
            else:
                content = json.dumps({
                    "tool": tool_name,
                    "success": False,
                    "message": "Tool call was not executed.",
                    "data": {},
                    "error": "not_executed",
                })
            messages.append({
                "role": "tool",
                "tool_call_id": tc.get("id", ""),
                "name": tool_name,
                "content": content,
            })

        return messages

    async def _build_context(self, request: AIRequest, session: Any) -> Any:
        """Build a ConversationContext from the runtime session + request.

        The preferences snapshot resolved by ``dispatch`` travels on the
        request, so the prompt and every tool use ONE snapshot instead of
        reading preferences twice.

        Uses the Conversation Layer's ContextBuilder so the Prompt
        Builder receives the exact object type it expects.

        The runtime context's provider/model is read from the
        ProviderManager — the single authoritative runtime state — never
        from the session default (``RuntimeSession.active_provider`` is
        ``"dummy"`` and is only synced when the persisted config is
        applied). The session value is used only as a fallback for test
        doubles that carry no provider manager.
        """
        from backend.ai.conversation.context_builder import (
            ContextBuilder,
            RuntimeContext,
        )

        runtime_provider = ""
        runtime_model = ""
        try:
            name = self._provider_manager.get_active_name()
            if isinstance(name, str) and name:
                runtime_provider = name
        except Exception:  # noqa: BLE001
            runtime_provider = ""
        if not runtime_provider:
            runtime_provider = getattr(session, "active_provider", "") or ""
        if runtime_provider:
            try:
                pconfig = self._provider_manager.get_provider_config(runtime_provider)
                if pconfig is not None:
                    model = getattr(pconfig, "default_model", "") or ""
                    if isinstance(model, str):
                        runtime_model = model
            except Exception:  # noqa: BLE001
                runtime_model = ""

        history_items = self._conversation.get_history(
            owner_id=request.owner_id,
            n=20,
            chat_id=int(request.chat_id or 0),
        )
        # Stage 1 already appended THIS turn's message to the session history
        # (it is persisted there), and the same text travels as the
        # USER_MESSAGE section. Rendering it inside [History] as well put the
        # owner's request into the payload twice.
        if (
            request.user_message
            and history_items
            and history_items[-1].role == "user"
            and history_items[-1].content == request.user_message
        ):
            history_items = history_items[:-1]
        from backend.ai.conversation.history import HistoryEntry
        history_entries: list[HistoryEntry] = []
        for item in history_items:
            history_entries.append(HistoryEntry(
                role=item.role,
                content=item.content,
            ))
        memory_data: dict[str, str] = {}
        if self._memory_manager is not None:
            try:
                # Bounded memory retrieval: off the event loop (repo calls are
                # synchronous) and hard-capped by time so a slow or hanging
                # store degrades to empty memory instead of stalling the
                # request. Cancellation always propagates.
                memory_data = await asyncio.wait_for(
                    asyncio.to_thread(
                        self._memory_manager.retrieve_for_prompt, request.owner_id
                    ),
                    timeout=MEMORY_READ_TIMEOUT_S,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "Memory retrieval failed for owner %s (timed out or errored): %r",
                    request.owner_id, exc,
                )
        return ContextBuilder().build(
            session=self._adapt_session(session, request),
            user_text=request.user_message,
            message_id=request.message_id,
            current_menu="main",
            reply=request.reply_context,
            runtime=RuntimeContext(
                ai_enabled=True,
                active_provider=runtime_provider,
                active_model=runtime_model,
                total_requests=self._metrics.total_executions,
                total_responses=self._metrics.successful_executions,
                turn_count=len(history_items),
            ),
            history=history_entries,
            memory=memory_data,
            preferences=(
                request.metadata.get("prompt_preferences")
                or self._load_preferences(request.owner_id)
            ),
        )

    @staticmethod
    def _resolve_content_language(
        request: AIRequest, global_value: Any,
    ) -> tuple[language_ai.LanguageDecision | None, tuple[str, str] | None]:
        """Resolve the request language, refusing unsupported values.

        A valid explicit request value is authoritative and the stored global
        preference is not consulted (so broken lower-priority data can never
        replace it). Without an explicit value, an unreadable stored preference
        is a configuration error, not a silent English selection.
        """
        explicit = getattr(request, "language", "")
        if isinstance(explicit, str) and explicit.strip():
            try:
                return language_ai.resolve(request=explicit), None
            except language_ai.LanguageError:
                return None, (LANGUAGE_INVALID_REQUEST, "request")
        try:
            return language_ai.resolve(global_value=global_value), None
        except language_ai.LanguageError:
            return None, (LANGUAGE_INVALID_PREFERENCE, "global")

    def _load_preference_record(self, owner_id: int) -> Any:
        """The ONE preferences record read for a request (``None`` on failure)."""
        try:
            from backend.ai.database.manager import get_repository_manager

            return get_repository_manager().preferences.get_or_create(owner_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Preferences load failed for owner %s: %r", owner_id, exc)
            return None

    def _load_preferences(
        self, owner_id: int, *, record: Any = _PREFERENCE_RECORD_UNSET,
    ) -> Any:
        """Build the prompt preference snapshot from the ONE read record.

        ``record=_PREFERENCE_RECORD_UNSET`` (the default) means the caller did
        not perform the read, so this method reads once. A deliberately
        supplied ``None`` means that read FAILED: no second read is performed and
        the documented English defaults apply. An invalid stored language is
        never rendered raw — a fixed safe label is used instead, so the explicit
        request language remains authoritative.
        """
        from backend.ai.conversation.context_builder import PreferencesContext

        try:
            if record is _PREFERENCE_RECORD_UNSET:
                record = self._load_preference_record(owner_id)
            if record is None:
                return PreferencesContext()
            raw_language = getattr(record, "language", "")
            try:
                language_text = language_ai.resolve(
                    global_value=raw_language,
                ).prompt_label
            except language_ai.LanguageError:
                language_text = LANGUAGE_INVALID_PREFERENCE_LABEL
            return PreferencesContext(
                language=language_text,
                personality=record.personality,
                response_style=record.response_style,
                custom_instructions=record.custom_instructions,
                auto_memory=record.auto_memory,
                auto_tools=record.auto_tools,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Preferences load failed for owner %s: %r", owner_id, exc)
            return PreferencesContext()

    def _adapt_session(self, session: Any, request: AIRequest | None = None) -> Any:
        """Adapt a RuntimeSession to the ConversationSession shape the
        ContextBuilder expects. We build a lightweight stand-in with
        the attributes ContextBuilder reads."""
        from backend.ai.conversation.state import ConversationState

        class _SessionView:
            __slots__ = (
                "session_id", "owner_id", "chat_id", "state",
                "current_panel", "current_category", "current_flow",
                "pending_action", "language", "timezone",
                "current_tool", "last_tool",
            )

            def __init__(self, s: Any, req: AIRequest | None = None) -> None:
                self.session_id = s.session_id
                self.owner_id = s.owner_id
                self.chat_id = req.chat_id if req else 0
                self.state = ConversationState.IDLE
                self.current_panel = ""
                self.current_category = ""
                self.current_flow = ""
                self.pending_action = ""
                decision = (
                    req.metadata.get("language_decision")
                    if req is not None else None
                )
                self.language = (
                    decision.prompt_label if decision is not None
                    else language_ai.resolve(request=req.language if req else None).prompt_label
                )
                self.timezone = req.timezone if req else "UTC"
                # The runtime session records every completed tool call
                # (ConversationManager.add_tool_result -> add_tool_call), so
                # [Tool Context] reports the real last tool instead of a
                # hardcoded None. current_tool stays empty unless a call is
                # actually pending: no tool runs while the prompt is built.
                recorded = getattr(s, "tool_history", None) or []
                last_call = recorded[-1] if recorded else None
                self.last_tool = (
                    str(last_call.get("name", "")) if isinstance(last_call, dict) else ""
                )
                pending_call = getattr(s, "pending_tool", None)
                self.current_tool = (
                    str(pending_call.get("name", ""))
                    if isinstance(pending_call, dict) else ""
                )

        return _SessionView(session, request)

    def _fail(
        self,
        exc: BaseException,
        stage: str,
        start: float,
        errors: list[str],
        metadata: dict[str, Any],
    ) -> EngineResult:
        """Build a failure EngineResult, record metrics AND telemetry."""
        latency = time.perf_counter() - start
        ai_latency.record_stage("error", 0.0, ai_latency.OUTCOME_FAILED, label=stage)
        msg = f"{stage}: {exc}"
        errors.append(msg)
        metadata.setdefault("stages", []).append(stage)
        safe_call(self._hooks, "on_error", msg, stage)
        logger.warning("Engine dispatcher failure at %s: %r", stage, exc)
        # Early-stage failures are real executions too: they must surface in
        # the AI Details/Health surfaces, so they get a normalized record with
        # honest unavailable token facts (never values from another request).
        metadata["token_source"] = "unavailable"
        metadata["failure_type"] = "internal"
        metadata["retry_count"] = 0
        metadata["fallback_used"] = False
        metadata["tool_call_count"] = 0
        metadata["context_tokens"] = 0
        result = EngineResult(
            success=False,
            latency=latency,
            warnings=[],
            errors=errors,
            metadata=metadata,
        )
        self._metrics.record(
            success=False,
            provider="",
            owner_id=0,
            latency=latency,
            prompt_chars=0,
            prompt_tokens=0,
            completion_tokens=0,
            error=msg,
        )
        record = None
        try:
            record = telemetry.record_execution(result, 0)
        except Exception:  # noqa: BLE001
            logger.debug("AI telemetry record failed", exc_info=True)
        self._persist_usage(record)
        return result
