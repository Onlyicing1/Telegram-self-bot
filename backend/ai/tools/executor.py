"""
ToolExecutor — executes tool calls from provider responses.

When a provider returns ``tool_calls`` in its ``ProviderResponse``, the
ToolExecutor is responsible for:

  1. Looking up each tool in the ToolRegistry.
  2. Checking permission level (DANGEROUS/ADMIN_ONLY require confirmation).
  3. Executing the tool with the provided arguments.
  4. Recording the result in tool history.
  5. Returning a list of ``ToolExecutionResult`` objects.

The executor is the SOLE component that calls ``tool.execute()``. The
Engine and Dispatcher never call tools directly.

Safety:
  - READ_ONLY, READ_WRITE, and DANGEROUS tools execute directly. This is
    a single-owner self-bot: the owner's outgoing message is the explicit
    instruction and authorization. Destructive tools enforce deterministic
    arguments in their own ``execute()``.
  - ADMIN_ONLY and CONFIRMATION_REQUIRED tools return a "confirmation
    required" result instead of executing. The caller (Engine) must
    surface this to the owner for confirmation. Once the owner EXPLICITLY
    confirms a server-created pending action, the caller re-issues the
    ORIGINAL stored tool call through ``execute_confirmed()`` — the only
    path that honors that explicit owner approval while keeping every
    other executor guarantee (registry lookup, argument handling,
    timeouts, history, error containment) identical. The ``confirmed``
    flag is never provider-visible: it is passed out-of-band by the
    Dispatcher after it consumes a valid pending confirmation.
  - Unknown tools return an error result.
  - Every execution is wrapped in try/except — the executor never raises.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from backend.ai import latency as ai_latency
from backend.ai.tools.base import ToolResult, requires_owner_confirmation
from backend.helper import symbols as sym
from backend.ai.tools import lifecycle as tool_events
from backend.ai.tools.context import ToolContext
from backend.ai.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

MAX_TOOLS_PER_TURN = 5
TOOL_TIMEOUT_SECONDS = 10
_DELETE_TOOL_NAMES = frozenset({
    "delete",
    "delete_replied",
    "delete_by_id",
    "delete_message_by_id",
    "delete_messages_by_ids",
})

_STATUS_LABELS: dict[str, str] = {
    "save": sym.label(sym.OP_SAVE, "Saving..."),
    "save_by_link": sym.label(sym.OP_SAVE, "Saving from link..."),
    "search": sym.label(sym.OP_SEARCH, "Searching saved items..."),
    "web_fetch": sym.label(sym.ICON_WEB, "Reading web page..."),
    "list_saves": sym.label(sym.CONTENT_STATIC, "Loading saved items..."),
    "database_stats": sym.label(sym.ICON_STATS, "Checking database..."),
    "delete": sym.label(sym.OP_DELETE, "Deleting..."),
    "delete_by_id": sym.label(sym.OP_DELETE, "Deleting saved item..."),
    "delete_replied": sym.label(sym.OP_DELETE, "Deleting..."),
    "delete_message_by_id": sym.label(sym.OP_DELETE, "Deleting..."),
    "delete_messages_by_ids": sym.label(sym.OP_DELETE, "Deleting..."),
    "list_recent_messages": sym.label(sym.CONTENT_STATIC, "Reading messages..."),
    "translate_history": sym.label(sym.ICON_TRANSLATE, "Translating messages..."),
    "summarize_history": sym.label(sym.ICON_SUMMARIZE, "Summarizing messages..."),
    "cited_summary": sym.label(sym.ICON_SUMMARIZE, "Building cited summary..."),
    "archive_evidence": sym.label(sym.OP_MANAGE, "Archiving evidence..."),
    "settings_get": sym.label(sym.OP_MANAGE, "Checking settings..."),
    "settings_set": sym.label(sym.OP_MANAGE, "Updating settings..."),
    "create_task": sym.label(sym.SCHEDULE_EVENT, "Creating task..."),
    "task_list": sym.label(sym.SCHEDULE_EVENT, "Reading tasks..."),
    "task_inspect": sym.label(sym.SCHEDULE_EVENT, "Reading task..."),
    "task_transition": sym.label(sym.SCHEDULE_EVENT, "Updating task..."),
    "task_delete": sym.label(sym.SCHEDULE_EVENT, "Deleting task..."),
    "todo_add": sym.label(sym.CONTENT_STATIC, "Adding todo..."),
    "todo_find": sym.label(sym.CONTENT_STATIC, "Reading todos..."),
    "todo_edit": sym.label(sym.CONTENT_STATIC, "Updating todo..."),
    "todo_step_add": sym.label(sym.CONTENT_STATIC, "Adding steps..."),
    "todo_step_list": sym.label(sym.CONTENT_STATIC, "Reading steps..."),
    "todo_step_transition": sym.label(sym.CONTENT_STATIC, "Updating step..."),
    "todo_step_edit": sym.label(sym.CONTENT_STATIC, "Updating step..."),
    "todo_step_delete": sym.label(sym.CONTENT_STATIC, "Deleting step..."),
    "send_message": sym.label(sym.ICON_SEND, "Sending message..."),
    "memory_store": sym.label(sym.ICON_MEMORY, "Remembering..."),
    "memory_list": sym.label(sym.ICON_MEMORY, "Reading memories..."),
    "get_bio": sym.label(sym.ICON_PROFILE, "Reading bio..."),
    "bio_show": sym.label(sym.ICON_PROFILE, "Checking bio..."),
    "bio_template": sym.label(sym.ICON_PROFILE, "Updating bio..."),
    "bio_text": sym.label(sym.ICON_PROFILE, "Updating bio..."),
    "bio_mood": sym.label(sym.ICON_PROFILE, "Updating bio..."),
    "bio_on": sym.label(sym.ICON_PROFILE, "Updating bio..."),
    "bio_off": sym.label(sym.ICON_PROFILE, "Updating bio..."),
    "username_show": sym.label(sym.ICON_PROFILE, "Checking username..."),
    "username_set": sym.label(sym.ICON_PROFILE, "Updating username..."),
    "organize_list": sym.label(sym.ICON_ORGANIZE, "Checking organization..."),
    "organize_clean": sym.label(sym.ICON_ORGANIZE, "Cleaning organization..."),
}


@dataclass(frozen=True)
class ToolExecutionResult:
    """The result of a single tool execution within a turn."""
    tool_name: str
    success: bool
    message: str
    data: dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0
    needs_confirmation: bool = False
    error: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "success": self.success,
            "message": self.message,
            "data": dict(self.data),
            "latency_ms": self.latency_ms,
            "needs_confirmation": self.needs_confirmation,
            "error": self.error,
        }


#: Errors that mean the tool was NEVER executed (rejected before the call).
#: They are attributed as ``skipped``, never as a failed execution, so a report
#: cannot count a validation refusal as tool time.
_NOT_EXECUTED_ERRORS = frozenset({
    "missing_name",
    "malformed_arguments",
    "not_found",
    "confirmation_required",
})


def _record_tool_latency(result: ToolExecutionResult, round_no: int) -> None:
    """Attribute ONE tool's measured duration/outcome to the active trace."""
    outcome = ai_latency.OUTCOME_OK
    reason = ""
    if result.needs_confirmation:
        outcome = ai_latency.OUTCOME_SKIPPED
        reason = "confirmation_required"
    elif result.error in _NOT_EXECUTED_ERRORS:
        outcome = ai_latency.OUTCOME_SKIPPED
        reason = result.error or "not_executed"
    elif not result.success:
        outcome = (
            ai_latency.OUTCOME_TIMEOUT if result.error == "timeout"
            else ai_latency.OUTCOME_FAILED
        )
        reason = result.error or ""
    ai_latency.record_stage(
        "tool_execution", result.latency_ms, outcome,
        tool=result.tool_name or "unknown", round=round_no,
        reason=reason,
    )


class ToolExecutor:
    """Executes tool calls from provider responses.

    The executor is the sole component that calls ``tool.execute()``.
    It enforces permission levels, rate limits, and error handling.
    """

    __slots__ = ("_registry", "_context", "_history_repo")

    def __init__(
        self,
        registry: ToolRegistry,
        context: ToolContext,
        history_repo: Any | None = None,
    ) -> None:
        self._registry = registry
        self._context = context
        self._history_repo = history_repo

    async def execute_calls(
        self,
        tool_calls: list[dict[str, Any]],
        owner_id: int = 0,
        session_id: str = "",
        status_callback: Callable[[str], Awaitable[None]] | None = None,
        context_override: ToolContext | None = None,
        round_no: int = 1,
    ) -> list[ToolExecutionResult]:
        """Execute a batch of tool calls from a provider response.

        Enforces MAX_TOOLS_PER_TURN. Tools requiring confirmation are
        returned as "needs_confirmation" without executing.

        If ``context_override`` is provided, it replaces the executor's
        base context for this batch — this is how per-request runtime
        context (chat_id, reply_msg, etc.) reaches the tools.
        """
        ctx = context_override or self._context
        results: list[ToolExecutionResult] = []

        for i, call in enumerate(tool_calls):
            if i >= MAX_TOOLS_PER_TURN:
                # ONE bounded failure per skipped call, never one for the whole
                # overflow: the continuation protocol requires a tool response
                # for EVERY assistant tool_call id, so results stay aligned
                # 1:1 with the call list (index i is the skipped call i).
                tool_events.emit(
                    "AI_TOOL_EXECUTION_FAILED",
                    request_id=str((ctx.extra or {}).get("request_id") or ""),
                    round_no=round_no,
                    tool_call_id=tool_events.call_id(call, round_no, i),
                    tool=str(call.get("name", "") or call.get("tool", "") or "(unknown)"),
                    provider=str((ctx.extra or {}).get("provider_name") or ""),
                    model=str((ctx.extra or {}).get("model_name") or ""),
                    status="rejected",
                    error="max_tools_exceeded",
                    detail=f"index={i + 1} limit={MAX_TOOLS_PER_TURN}",
                )
                skipped_result = ToolExecutionResult(
                    tool_name=str(call.get("name", "") or call.get("tool", "") or "(unknown)"),
                    success=False,
                    message="Tool call limit reached for this turn.",
                    error="max_tools_exceeded",
                )
                results.append(skipped_result)
                ai_latency.record_stage(
                    "tool_execution", 0.0, ai_latency.OUTCOME_SKIPPED,
                    tool=skipped_result.tool_name, round=round_no,
                    reason="max_tools_exceeded",
                )
                continue

            tool_name = call.get("name", "") or call.get("tool", "")
            if status_callback and tool_name:
                label = _STATUS_LABELS.get(tool_name, f"⏳ Running {tool_name}...")
                try:
                    await status_callback(label)
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "ToolExecutor: status callback failed for '%s': %s",
                        tool_name, type(exc).__name__,
                    )

            result = await self._execute_single(
                call, owner_id, session_id, ctx,
                round_no=round_no, call_index=i,
            )
            _record_tool_latency(result, round_no)
            results.append(result)

        return results

    async def execute_confirmed(
        self,
        call: dict[str, Any],
        owner_id: int = 0,
        session_id: str = "",
        status_callback: Callable[[str], Awaitable[None]] | None = None,
        context_override: ToolContext | None = None,
        round_no: int = 1,
    ) -> ToolExecutionResult:
        """Execute ONE tool call whose confirmation boundary is satisfied.

        Called by the Dispatcher confirmation round-trip: after the owner
        explicitly confirms a pending ADMIN_ONLY / CONFIRMATION_REQUIRED
        action, the ORIGINAL stored call (frozen tool name + arguments) is
        re-issued through this method. Only the Dispatcher calls it, and
        only with a call rebuilt from a consumed ``PendingConfirmation`` —
        never with a model-invented call. The executor remains the sole
        component that calls ``tool.execute()``; registry lookup, argument
        handling, timeouts, history, and error containment are unchanged.
        """
        ctx = context_override or self._context
        tool_name = call.get("name", "") or call.get("tool", "")
        if status_callback and tool_name:
            label = _STATUS_LABELS.get(tool_name, f"⏳ Running {tool_name}...")
            try:
                await status_callback(label)
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "ToolExecutor: status callback failed for '%s': %s",
                    tool_name, type(exc).__name__,
                )
        result = await self._execute_single(
            call, owner_id, session_id, ctx, confirmed=True, round_no=round_no
        )
        _record_tool_latency(result, round_no)
        return result

    async def _execute_single(
        self,
        call: dict[str, Any],
        owner_id: int,
        session_id: str,
        context: ToolContext | None = None,
        *,
        confirmed: bool = False,
        round_no: int = 1,
        call_index: int = 0,
    ) -> ToolExecutionResult:
        """Execute a single tool call. Never raises."""
        ctx = context or self._context
        tool_name = call.get("name", "") or call.get("tool", "")
        arguments = call.get("arguments", {}) or call.get("parameters", {})
        extra = ctx.extra or {}
        # Every event of one AI request carries its own request id (built once
        # by the Dispatcher) and the round it belongs to, so a tool call that
        # spans several continuation rounds stays correlatable.
        trace: dict[str, Any] = {
            "request_id": str(extra.get("request_id") or ""),
            "round_no": round_no,
            "tool_call_id": tool_events.call_id(call, round_no, call_index),
            "tool": tool_name,
            "provider": str(extra.get("provider_name") or ""),
            "model": str(extra.get("model_name") or ""),
        }

        if not tool_name:
            tool_events.emit(
                "AI_TOOL_CALL_VALIDATION_FAILED",
                status="rejected", error="missing_name",
                detail="the tool call carried no name",
                level=logging.WARNING, **trace,
            )
            return ToolExecutionResult(
                tool_name="(unknown)",
                success=False,
                message="Tool call missing 'name' field.",
                error="missing_name",
            )

        if call.get("malformed_arguments"):
            # Malformed arguments are a STRUCTURED failure: the tool is
            # never executed with fake {} arguments.
            detail = call.get("arguments_error") or "arguments could not be parsed"
            tool_events.emit(
                "AI_TOOL_CALL_VALIDATION_FAILED",
                status="rejected", error="malformed_arguments",
                level=logging.WARNING, **trace,
            )
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                message=f"Tool '{tool_name}' was not executed: {detail}.",
                error="malformed_arguments",
            )

        if not isinstance(arguments, dict):
            tool_events.emit(
                "AI_TOOL_CALL_VALIDATION_FAILED",
                status="rejected", error="malformed_arguments",
                detail=f"args_type={type(arguments).__name__}",
                level=logging.WARNING, **trace,
            )
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                message=f"Tool '{tool_name}' received non-object arguments.",
                error="malformed_arguments",
            )

        tool = self._registry.get(tool_name)
        if tool is None:
            tool_events.emit(
                "AI_TOOL_LOOKUP_FAILED",
                status="not_registered", error="not_found",
                level=logging.WARNING, **trace,
            )
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                message=f"Tool '{tool_name}' is not registered.",
                error="not_found",
            )

        # ``confirmed`` is set ONLY by execute_confirmed(), which the
        # Dispatcher uses to re-issue an already-owner-approved pending
        # action. Every other validation below still applies.
        if not confirmed and not self._is_auto_executable(tool):
            tool_events.emit(
                "AI_TOOL_CONFIRMATION_REQUIRED",
                status="blocked", error="confirmation_required", **trace,
            )
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                message=(
                    f"Tool '{tool_name}' requires owner confirmation before it "
                    "can be executed."
                ),
                needs_confirmation=True,
                error="confirmation_required",
            )

        tool_events.emit(
            "AI_TOOL_EXECUTION_STARTED",
            status="started",
            detail=tool_events.arg_shape(arguments),
            level=logging.DEBUG,
            **trace,
        )
        start = time.perf_counter()
        try:
            # Long-running tools (e.g. Deep Save media transfer) must not be
            # cancelled by the generic short tool timeout. Delete has its own
            # bounded deadline because bounded history verification plus
            # chunked Telegram deletion can legitimately exceed ten seconds.
            # The tool remains bounded; this is not an unbounded exemption.
            if getattr(tool, "long_running", False):
                tool_result: ToolResult = await tool.execute(ctx, arguments)
            else:
                timeout_seconds = getattr(tool, "timeout_seconds", TOOL_TIMEOUT_SECONDS)
                tool_result: ToolResult = await asyncio.wait_for(
                    tool.execute(ctx, arguments),
                    timeout=timeout_seconds,
                )
            latency_ms = (time.perf_counter() - start) * 1000

            self._record_history(owner_id, session_id, tool_name, arguments, tool_result, latency_ms)

            from backend.ai import persistence
            persistence.schedule_audit(
                lambda: persistence.record_tool_call(
                    owner_id, session_id, tool_name, arguments,
                    tool_result.success, tool_result.message, latency_ms,
                ),
                name="ai:record-tool-call",
            )

            if tool_result.success:
                tool_events.emit(
                    "AI_TOOL_EXECUTION_SUCCEEDED",
                    status="success",
                    elapsed_ms=latency_ms,
                    detail=(
                        f"result_type=success "
                        f"message_chars={len(tool_result.message or '')} "
                        f"data_keys={len(tool_result.data or {})}"
                    ),
                    level=logging.DEBUG,
                    **trace,
                )
            else:
                tool_events.emit(
                    "AI_TOOL_EXECUTION_FAILED",
                    status="failed",
                    error="tool_result_unsuccessful",
                    elapsed_ms=latency_ms,
                    detail=(
                        f"result_type=failure "
                        f"message_chars={len(tool_result.message or '')}"
                    ),
                    level=logging.WARNING,
                    **trace,
                )
            return ToolExecutionResult(
                tool_name=tool_name,
                success=tool_result.success,
                message=tool_result.message,
                data=tool_result.data,
                latency_ms=latency_ms,
            )
        except asyncio.TimeoutError:
            latency_ms = (time.perf_counter() - start) * 1000
            tool_events.emit(
                "AI_TOOL_EXECUTION_TIMEOUT",
                status="timeout",
                error="timeout",
                elapsed_ms=latency_ms,
                detail=(
                    f"timeout_s={getattr(tool, 'timeout_seconds', TOOL_TIMEOUT_SECONDS)}"
                ),
                level=logging.WARNING,
                **trace,
            )
            if tool_name in _DELETE_TOOL_NAMES:
                logger.warning(
                    "DELETE_TIMEOUT request_id=%s tool=%s elapsed_ms=%.1f",
                    (ctx.extra or {}).get("request_id", "-"), tool_name, latency_ms,
                )
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                message=f"Tool '{tool_name}' timed out.",
                latency_ms=latency_ms,
                error="timeout",
            )
        except Exception as exc:  # noqa: BLE001
            latency_ms = (time.perf_counter() - start) * 1000
            error_msg = f"{type(exc).__name__}: {exc}"
            # The exception TYPE is the bounded classification; its message may
            # carry a credential or user content, so it is never logged.
            tool_events.emit(
                "AI_TOOL_EXECUTION_FAILED",
                status="failed",
                error=f"exception:{type(exc).__name__}",
                elapsed_ms=latency_ms,
                level=logging.WARNING,
                **trace,
            )
            return ToolExecutionResult(
                tool_name=tool_name,
                success=False,
                message=f"Tool execution error: {error_msg}",
                latency_ms=latency_ms,
                error=error_msg,
            )

    def _is_auto_executable(self, tool: Any) -> bool:
        """Check if a tool can execute without a confirmation round-trip.

        READ_ONLY, READ_WRITE, and DANGEROUS tools execute directly: the
        owner's message IS the authorization in this single-owner self-bot,
        and destructive tools validate deterministic arguments themselves.
        ADMIN_ONLY and CONFIRMATION_REQUIRED still require confirmation — the
        predicate is shared with the task-creation eligibility boundary so a
        durable task can never store an action this gate would always block.
        """
        return not requires_owner_confirmation(tool)

    def _record_history(
        self,
        owner_id: int,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        result: ToolResult,
        latency_ms: float,
    ) -> None:
        """Record a tool execution in history (if repository available)."""
        if self._history_repo is None:
            return
        try:
            from backend.ai.database.tool_history_repository import ToolHistoryRecord
            record = ToolHistoryRecord(
                id=str(uuid.uuid4()),
                owner_id=owner_id,
                session_id=session_id,
                tool_name=tool_name,
                arguments=arguments,
                result_success=result.success,
                result_message=result.message,
                result_data=result.data,
                latency_ms=latency_ms,
            )
            self._history_repo.create(record)
        except Exception as exc:
            logger.warning("ToolExecutor: failed to record history: %s", exc)
