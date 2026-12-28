"""
Unified AI activation handler — supports trigger mode and reply mode.

TRIGGER MODE:
  Owner sends "Nova Hello" → trigger word "Nova" is stripped →
  prompt becomes "Hello".

REPLY MODE:
  Owner replies to any message and sends the trigger word.

  When replying to an AI message:
    - The FULL previous AI response is injected as reply CONTEXT.
    - The user's new text (after the trigger word) is the ACTUAL user message.
    - The old AI response is NEVER used as the new user message.

  If the owner replies with only the trigger word (no extra text):
    - The replied-to AI message is still CONTEXT only.
    - The user message becomes a generic continuation prompt
      (e.g. "Continue" or "Tell me more about the above").

REPLY-TO-AI MODE (no trigger word needed):
  Owner replies to a known AI message with plain text that does NOT
  start with a trigger word.  The reply is detected BEFORE the trigger
  rejection, so the AI is activated with:
    - The user's full text as the user message.
    - The replied-to AI message as high-priority context.

Both modes enter the SAME execution pipeline:
  1. Build AIRequest with appropriate reply_context
  2. Edit the triggering message to show "Thinking..."
  3. Execute through engine.execute()
  4. Deliver the final response via the centralized delivery module

Short responses edit the original message in-place (zero-spam).
Oversized responses are safely split and delivered in chunks.
"""
import asyncio
import contextvars
import logging
import os
import time
from typing import Any
from backend.helper import symbols as sym

from telethon import events

from backend.bot.handlers.guard import is_owner
from backend.diagnostics import record_event
from backend.runtime.tracer import trace
from backend.ai import diagnostics as ai_diag
from backend.ai import latency as ai_latency

logger = logging.getLogger(__name__)

_engine = None
_owner_id: int = 0
_tz_str: str = "UTC"
#: TTL cache of the owner's ``ai_config`` snapshot: the trigger words AND the
#: row they were read from. The snapshot is cached with them so a cache hit
#: still threads the DURABLE row (the presentation preference lives in it)
#: instead of forcing the callers to fall back to a compiled default.
_trigger_cache: dict[str, Any] = {"en": "", "fa": "", "ts": 0.0, "config": None}
_CACHE_TTL = 30.0
_AI_TIMEOUT = 60.0
#: Envelope for one AI EXECUTION (not for waiting on a concurrency slot, which
#: keeps ``_AI_TIMEOUT``). The inner work is already bounded: every provider HTTP
#: call carries ``ProviderConfig.timeout`` (30s), the tool loop is bounded by
#: ``MAX_TOOL_ROUNDS``, and the tool executor exempts ``long_running`` tools from
#: the generic 10s tool timeout. A 60s envelope silently defeated that exemption:
#: chunked history work (and Deep Save) were killed mid-flight and surfaced as a
#: timeout instead of a result. This is the backstop, and it must be wide enough
#: for the work the tool contract already declares long-running.
_AI_EXECUTE_TIMEOUT = 240.0
_AI_MAX_CONCURRENCY = 4
_RPC_T = 30.0

# The ``ai_config`` snapshot the activation handler already read (triggers),
# visible to the presentation helpers for the request's lifetime. This avoids
# a second durable config read per AI message — the preference is threaded,
# never re-fetched. No cache: it is set fresh for every request.
_PREFETCHED_CONFIG: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "prefetched_ai_config", default=None
)

# Appended to the text reply ONLY when the Taskloom wizard panel could not be
# sent (helper bot unavailable): the owner still needs an actionable path to
# the SAME structured creation flow.
_WIZARD_UNAVAILABLE_HINT = (
    f"Open **Menu → Taskloom → {sym.OP_CREATE} New task** to set this up with structured options."
)
_ai_semaphore: asyncio.Semaphore | None = None

# Sentinel for "the caller has not fetched the replied message yet". A real
# fetch can legitimately return None (= no replied message), so None cannot
# double as "not fetched".
_REPLY_UNFETCHED = object()

# Tools whose successful execution must end silently: the Telegram deletion
# is the only visible effect, and a confirmation must never become a message.
_DELETE_TOOL_NAMES = frozenset({
    "delete",
    "delete_replied",
    "delete_by_id",
    "delete_message_by_id",
    "delete_messages_by_ids",
})


def _is_silent_delete(result) -> bool:
    """True when the request executed a pure delete round that fully succeeded.

    Delete runs silently by design: the deletion itself is the only visible
    effect, so the tool-result confirmation (counts, considered messages)
    stays internal — logs, conversation history, and telemetry — and never
    becomes a Telegram message. A failed delete is NOT silent: the error must
    reach the user and can never be mistaken for a success confirmation.
    """
    tool_results = (result.metadata or {}).get("tool_results") or []
    if not tool_results:
        return False
    for item in tool_results:
        if item.get("tool_name") not in _DELETE_TOOL_NAMES:
            return False
    return all(bool(item.get("success")) for item in tool_results)


def _is_media_result(result) -> bool:
    """True when the engine answered through the media-processing boundary.

    The dispatcher stamps ``metadata["ai_action"]`` on every fast-path result;
    ``action == "media_analysis"`` identifies the media route, whose answer is
    ONE logical value — a single extraction, transcript or analysis. Such a
    result must reach Telegram as ONE controlled response instead of one
    message per page, so it is delivered by ``deliver_single_message``.
    """
    action = (getattr(result, "metadata", None) or {}).get("ai_action") or {}
    return isinstance(action, dict) and action.get("action") == "media_analysis"


def _wizard_signal(result) -> dict | None:
    """The Taskloom-wizard signal a tool result asked the delivery layer to surface.

    Only a ``create_task`` result that could not produce a COMPLETE task
    definition carries it (an unsupported capability, or a candidate-level
    interpretation failure). Provider, timeout, and persistence failures
    carry nothing: retrying is the right answer there, not filling in a form.
    """
    metadata = getattr(result, "metadata", None) or {}
    for item in metadata.get("tool_results") or []:
        if not isinstance(item, dict) or item.get("tool_name") != "create_task":
            continue
        data = item.get("data")
        if isinstance(data, dict) and data.get("open_taskloom_wizard"):
            return data
    return None


def _history_synthesis_status(result) -> str:
    """The history summary status carried by a completed tool result.

    ``partial`` means every section was processed but the final merge failed;
    it is a synthesis fact, never a Telegram delivery fact. Delivery keeps its
    own ``delivery_confirmed`` / ``delivery_outcome`` fields so the two
    failures can never be confused in logs or user-facing status.
    """
    metadata = getattr(result, "metadata", None) or {}
    for item in metadata.get("tool_results") or []:
        if not isinstance(item, dict):
            continue
        if item.get("tool_name") != "summarize_history":
            continue
        data = item.get("data")
        if not isinstance(data, dict):
            continue
        status = str(data.get("synthesis_status") or "").strip()
        if status:
            return status
    return ""


def _wizard_notice(signal: dict) -> str:
    """One honest, bounded line explaining why the structured wizard opened."""
    reason = str(signal.get("wizard_reason") or "").strip()
    capability = " ".join(str(signal.get("capability") or "").split())[:80]
    if reason == "unsupported_capability" and capability:
        return f"{sym.STATE_WARNING} `{capability}` cannot be scheduled as one sentence — choose the options below."
    if reason == "incomplete_request":
        return (
            f"{sym.STATE_WARNING} This task needs a schedule (and content details) the request "
            "did not fully specify — choose them below."
        )
    return f"{sym.STATE_WARNING} I need a few structured choices for this task — fill them in below."


async def _open_task_wizard(event, client, owner_id: int, signal: dict) -> bool:
    """Open the EXISTING Taskloom creation wizard for a task request the
    natural-language path could not complete.

    Returns True only when the Glass UI panel was actually sent. The wizard
    draft is reset with an explanatory notice; nothing is prefilled from the
    request and nothing is persisted — the owner's own choices still build the
    candidate that the same ``TaskCreationService`` / ``TaskRepository`` store.
    """
    from backend.bot.handlers import taskloom
    from backend.helper import send_inline_panel
    from backend.helper.rpc_timeout import rpc_await

    chat_id = getattr(event, "chat_id", None)
    if not isinstance(chat_id, int):
        return False
    taskloom.reset_wizard_draft(owner_id, notice=_wizard_notice(signal))
    try:
        opened = await rpc_await(
            send_inline_panel(client, chat_id, taskloom.WIZARD_PANEL_QUERY),
            timeout=_RPC_T,
            label="taskloom.wizard_bridge",
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("AI handler: task wizard panel send failed: %s", exc)
        return False
    if not opened:
        return False
    try:
        await rpc_await(
            event.delete(), timeout=_RPC_T, label="taskloom.wizard_bridge_delete"
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("AI handler: wizard bridge placeholder delete skipped: %s", exc)
    return True


def _get_concurrency_semaphore() -> asyncio.Semaphore:
    """Return the process-wide AI concurrency limiter.

    Bounds how many AI requests can run at once so a burst of messages
    cannot accumulate unbounded ``ai_active`` requests. Overridable via
    the ``AI_MAX_CONCURRENCY`` environment variable.
    """
    global _ai_semaphore
    if _ai_semaphore is None:
        try:
            limit = int(os.getenv("AI_MAX_CONCURRENCY", str(_AI_MAX_CONCURRENCY)))
        except (TypeError, ValueError):
            limit = _AI_MAX_CONCURRENCY
        _ai_semaphore = asyncio.Semaphore(max(1, limit))
    return _ai_semaphore


def configure(engine, owner_id: int, tz_str: str) -> None:
    global _engine, _owner_id, _tz_str
    _engine = engine
    _owner_id = owner_id
    _tz_str = tz_str


def _get_engine():
    global _engine
    if _engine is not None:
        return _engine
    try:
        from backend.ai.engine.engine import get_engine
        _engine = get_engine()
        return _engine
    except Exception as exc:
        logger.error("AI handler: could not get engine: %s", exc, exc_info=True)
        return None


async def _load_triggers(owner_id: int) -> tuple[str, str, dict | None]:
    """Resolve the owner's trigger words (TTL-cached) and hand back the row.

    The third value is the ``ai_config`` snapshot this call read — and on a
    cache hit it is the snapshot that read stored, because the presentation
    preference lives in the same row as the triggers. Returning ``None`` here
    for a cache hit would push every caller that needs the preference onto the
    compiled default for the whole TTL window, i.e. a persisted
    ``show_question = true`` would be ignored by the reply renderer. ``None``
    is only returned when no row could be read at all.

    The caller passes the snapshot to the config restore so one request reads
    that row at most once.
    """
    now = time.monotonic()
    if (now - _trigger_cache["ts"]) < _CACHE_TTL and _trigger_cache["en"] is not None:
        return _trigger_cache["en"], _trigger_cache["fa"], _trigger_cache.get("config")
    try:
        from backend.ai.config_store import get_config
        config = await get_config(owner_id)
        en = config.get("trigger_en", "") or ""
        fa = config.get("trigger_fa", "") or ""
        _trigger_cache["en"] = en
        _trigger_cache["fa"] = fa
        _trigger_cache["ts"] = now
        # Same request, same row: the restore reuses THIS snapshot instead of
        # issuing a second identical read. It is also retained by the trigger
        # cache so a later cache hit threads the same durable row rather than
        # falling back to compiled defaults.
        _trigger_cache["config"] = config
        return en, fa, config
    except Exception as exc:
        logger.warning("AI handler: failed to load triggers: %s", exc)
        _trigger_cache["config"] = None
        return "", "", None


def invalidate_config_cache() -> None:
    """Drop the cached ``ai_config`` snapshot so the next request re-reads it.

    Called after an interactive settings change (e.g. the AI → Settings
    "my message in replies" toggle) so the change is visible on the very next
    message instead of up to ``_CACHE_TTL`` later.
    """
    _trigger_cache["ts"] = 0.0
    _trigger_cache["config"] = None


async def _restore_config(owner_id: int, config: dict | None = None) -> None:
    # Single shared restore: provider/model → apply_runtime_selection,
    # temperature/max_tokens → the active provider's runtime config,
    # conversation session sync, system prompt. Same path as boot.
    try:
        from backend.ai.engine.engine import apply_persisted_config
        await apply_persisted_config(owner_id, config=config)
    except Exception as exc:
        logger.warning("AI handler: config restore failed: %s", exc)


def _show_question_pref(owner_id: int, config: dict | None = None) -> bool:
    """The owner's "show my message in replies" presentation preference.

    Durable: read through the existing AI-config path (``config_store``),
    never from any RAM store. The caller's already-loaded ``ai_config``
    snapshot is authoritative when present (that is the same row the request
    resolved its triggers from); the request-scoped context value is used as
    the fallback for call sites that do not hold the snapshot. Only when no
    snapshot exists at all is the compiled default used.
    """
    for candidate in (config, _context_config()):
        if candidate is not None and "show_question" in candidate:
            return bool(candidate["show_question"])
    from backend.ai.config_store import _DEFAULTS

    return bool(_DEFAULTS["show_question"])


def _context_config() -> dict | None:
    """The request's ``ai_config`` snapshot, or ``None`` outside a request."""
    try:
        return _PREFETCHED_CONFIG.get()
    except LookupError:
        return None


def _format_thinking(user_message: str, show_question: bool) -> str:
    from backend.ai.tools.delivery import format_thinking

    return format_thinking(user_message, show_question)


def _format_error(user_message: str, error: str, show_question: bool) -> str:
    from backend.ai.tools.delivery import format_failure

    return format_failure(user_message, f"Error\n{error}", show_question)


def _format_failure(user_message: str, notice: str, show_question: bool) -> str:
    from backend.ai.tools.delivery import format_failure

    return format_failure(user_message, notice, show_question)


def _media_failure_notice(metadata: dict, raw: str) -> str:
    """Honest notice for a MEDIA failure: the failing leg and its bounded reason.

    The media path reports its OWN failure identity (``media_failure_stage`` plus
    an already-sanitized ``media_failure_reason``), so the owner is told which leg
    failed instead of receiving the generic provider sentence — the collapse that
    made a live media/STT failure indistinguishable from an unrelated provider
    outage. No credential, media payload or Telegram identifier can appear here:
    the media layers never place one in the reason.
    """
    from backend.services.media_service import bounded_reason

    stage = str(metadata.get("media_failure_stage") or "").strip() or "media"
    reason = str(metadata.get("media_failure_reason") or "").strip() or bounded_reason(raw)
    return "\n".join([f"{sym.STATE_FAILED} Couldn't process this media", f"{stage}: {reason}"])


def _failure_notice(result) -> str:
    """Compact, human notice for a failed AI execution.

    Reads ONLY the dispatcher's normalized metadata — never raw provider
    errors, HTTP codes, or tracebacks. Each line answers one question:
    what happened, why, and whether recovery was attempted.

    A media failure is answered from its own identity (stage + bounded reason):
    collapsing it into the generic provider sentence is exactly what hid the
    failing media leg from both the logs and the owner.
    """
    from backend.ai.engine.telemetry import humanize_failure
    from backend.services.media_service import MEDIA_FAILURE_TYPE

    metadata = getattr(result, "metadata", None) or {}
    errors = getattr(result, "errors", None) or []
    raw = str(errors[-1]) if errors else str(getattr(result, "response", "") or "")
    ftype = str(metadata.get("failure_type", "") or "")
    if ftype == MEDIA_FAILURE_TYPE:
        return _media_failure_notice(metadata, raw)
    if not ftype:
        return _humanize_error(raw)
    reason = humanize_failure(ftype, raw)
    recovery: list[str] = []
    retries = int(metadata.get("retry_count", 0) or 0)
    if retries > 0:
        recovery.append(f"{retries} retr{'y' if retries == 1 else 'ies'}")
    if metadata.get("fallback_used"):
        # A same-provider model backup is a different recovery step from a
        # provider failover; state which one actually ran when the dispatcher
        # preserved that detail.
        recovery.append(
            "backup model tried"
            if metadata.get("model_fallback_used")
            else "backup tried"
        )
    lines = [f"{sym.STATE_FAILED} Couldn't get a response", reason]
    if ftype == "auth":
        lines.append("Check your API key configuration.")
    if recovery:
        lines.append(f"{sym.OP_REFRESH} {' · '.join(recovery)}")
    return "\n".join(lines)


def _describe_empty_result(result) -> str:
    """Turn an empty EngineResult into a meaningful, deterministic message.

    Replaces the generic "AI returned no response." masking by reading the
    dispatcher's finish-state classification.
    """
    metadata = result.metadata or {}
    finish_state = metadata.get("finish_state", "")
    finish_reason = metadata.get("finish_reason", "") or ""
    if finish_state == "tool_rounds_exhausted":
        pending = len(metadata.get("pending_tool_calls", []))
        rounds = metadata.get("tool_rounds_executed", 0)
        return (
            f"Tool round limit reached after {rounds} round(s) — "
            f"{pending} pending tool call(s) were not executed."
        )
    if finish_state == "tool_only":
        return "The AI requested tools but produced no final text response."
    if finish_state == "provider_blocked":
        suffix = f" ({finish_reason})" if finish_reason else ""
        return f"Response blocked by the provider{suffix}."
    if finish_state == "token_truncated":
        return "Response truncated because the token limit was reached."
    if finish_state == "empty":
        suffix = f" (provider finish reason: {finish_reason})" if finish_reason else ""
        return f"AI returned no response.{suffix}"
    return "AI returned no response."


def _tool_execution_note(metadata: dict) -> str:
    """Truthful owner-facing note about tool execution, or ``""``.

    The round-limit sentence is only true when the calls were never
    dispatched. A call that EXECUTED but whose result could not be recorded
    gets its own sentence: telling the owner it "was not executed" would be
    false, and it also hides a real side effect that already happened.
    """
    notes: list[str] = []
    if metadata.get("tool_rounds_exhausted"):
        pending = len(metadata.get("pending_tool_calls") or [])
        notes.append(
            f"{sym.STATE_WARNING} Tool round limit reached — "
            f"{pending} pending tool call(s) were not executed."
        )
    if metadata.get("tool_result_recording_failed"):
        notes.append(
            f"{sym.STATE_WARNING} The action ran, but its result could not be "
            "saved to history."
        )
    return "\n\n".join(notes)


def _humanize_error(error: str) -> str:
    """Convert an internal AI failure into a clean, provider-agnostic message.

    Provider internals (429, model not found, cooldown, HTTP status codes,
    connection resets) stay in the logs — the Telegram response only ever
    carries an actionable, non-leaky message. Only authentication failures
    (a genuine configuration problem the owner must fix) are surfaced, and
    still without the raw provider detail.
    """
    error_lower = error.lower()
    if (
        "401" in error_lower or "403" in error_lower
        or "unauthorized" in error_lower or "invalid api key" in error_lower
    ):
        return "AI provider authentication failed. Check your API key configuration."
    if (
        "all ai providers failed" in error_lower
        or "429" in error_lower or "rate" in error_lower
        or "cooling" in error_lower or "cooldown" in error_lower
        or "timeout" in error_lower or "timed out" in error_lower
        or "model not found" in error_lower or "404" in error_lower
        or "connection" in error_lower or "network" in error_lower
        or "dns" in error_lower or "unavailable" in error_lower
    ):
        return "AI is temporarily unavailable. Please try again shortly."
    return error[:200] if error else "Unknown error."


def _conversation_session_id(owner_id: int, chat_id: Any) -> str:
    """Stable conversation identity for one owner in one Telegram chat.

    The id is deterministic across restarts, so persisted history restores
    into the same chat-scoped session. Different chats of the same owner
    always produce different ids and can never share history.
    """
    return f"owner-{int(owner_id)}-chat-{int(chat_id or 0)}"


# How much replied-to text reaches the prompt. This is the ACTUAL message
# (bounded), not the old 200-character snippet.
_REPLY_TEXT_LIMIT = 2000
# Recursive reply chain: at most 15 messages TOTAL, counting the message the
# owner replied to, read one bounded hop at a time inside that same chat.
_REPLY_CHAIN_MESSAGES = 15
# Per-ancestor text and whole-chain text bounds, so a long chain cannot
# outgrow the reply context it belongs to.
_REPLY_CHAIN_TEXT_LIMIT = 700
_REPLY_CHAIN_TOTAL_CHARS = 7000
# Wall-clock bounds for the whole chain walk and for one hop. A slow or
# missing message degrades to the chain read so far; it never blocks the
# request and it never reads chat history.
_REPLY_CHAIN_DEADLINE_S = 6.0
_REPLY_HOP_TIMEOUT_S = 3.0


def _reply_message_text(message: Any) -> str:
    text = getattr(message, "message", None)
    if text is None:
        text = getattr(message, "text", None)
    return text.strip() if isinstance(text, str) else ""


def _reply_message_timestamp(message: Any) -> str:
    from datetime import timezone

    try:
        dt = getattr(message, "date", None)
        if not dt:
            return ""
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    except Exception:
        return ""


async def _fetch_reply_chain(
    client: Any,
    chat_id: int,
    first_parent_id: int,
    *,
    stop_ids: tuple[int, ...] = (),
    max_messages: int = _REPLY_CHAIN_MESSAGES - 1,
) -> list[Any]:
    """Read the replied-to message's ``reply_to`` chain, oldest first.

    One bounded ``get_messages(chat_id, ids=...)`` call per hop, never a
    history scan. The walk stops at the first of: no parent, the per-request
    message limit, an unavailable message, a hop whose message belongs to
    another chat, a repeated/cyclic id, a failed read, or the deadline. The
    returned list is chronological (oldest ancestor first) and each entry is
    a real Telegram message object.
    """
    chain: list[Any] = []
    seen = {int(value) for value in stop_ids if value}
    current_id = int(first_parent_id or 0)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _REPLY_CHAIN_DEADLINE_S

    while current_id > 0 and len(chain) < max_messages:
        if current_id in seen:
            logger.debug("AI handler: reply chain cycle at %s", current_id)
            break
        remaining = deadline - loop.time()
        if remaining <= 0:
            logger.debug("AI handler: reply chain deadline reached")
            break
        seen.add(current_id)
        try:
            fetched = await asyncio.wait_for(
                client.get_messages(chat_id, ids=current_id),
                timeout=min(_REPLY_HOP_TIMEOUT_S, remaining),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — optional context
            logger.debug("AI handler: reply chain hop %s failed: %s", current_id, exc)
            break
        message = fetched[0] if isinstance(fetched, list) else fetched
        if message is None:
            break
        message_chat = getattr(message, "chat_id", None)
        if message_chat is not None and int(message_chat or 0) != int(chat_id):
            logger.debug(
                "AI handler: reply chain hop %s left chat %s", current_id, chat_id
            )
            break
        if int(getattr(message, "id", 0) or 0) != current_id:
            # A read that returns a different message is not this hop: stop
            # rather than attach content to the wrong id.
            logger.debug(
                "AI handler: reply chain hop %s returned another message",
                current_id,
            )
            break
        chain.append(message)
        next_id = getattr(message, "reply_to_msg_id", None)
        current_id = int(next_id) if isinstance(next_id, int) and next_id > 0 else 0

    chain.reverse()
    return chain


def _build_reply_chain(messages: list[Any]) -> tuple[Any, ...]:
    """Bound the fetched chain into model-facing records (oldest → newest)."""
    from backend.ai.conversation.context_builder import ReplyChainMessage
    from backend.ai.media import classify_message

    records: list[Any] = []
    for message in messages:
        try:
            info = classify_message(message)
            media_type = info.media_type or ""
            text = (info.text or info.caption or "")[:_REPLY_CHAIN_TEXT_LIMIT]
        except Exception:
            media_type = ""
            text = _reply_message_text(message)[:_REPLY_CHAIN_TEXT_LIMIT]
        sender = getattr(message, "sender", None)
        first = getattr(sender, "first_name", "") or ""
        last = getattr(sender, "last_name", "") or ""
        sender_name = (f"{first} {last}").strip()
        records.append(ReplyChainMessage(
            message_id=int(getattr(message, "id", 0) or 0),
            sender_name=sender_name,
            media_type=media_type,
            text=text,
            timestamp=_reply_message_timestamp(message),
        ))

    # Drop the OLDEST ancestors first when the whole chain is too long: the
    # nearest messages are what the replied-to message was answering.
    total = sum(len(record.text) for record in records)
    while len(records) > 1 and total > _REPLY_CHAIN_TOTAL_CHARS:
        total -= len(records[0].text)
        records.pop(0)
    return tuple(records)


async def _extract_reply_context(
    event, client, user_text: str, reply_msg: Any = _REPLY_UNFETCHED,
) -> tuple[str, "ReplyContext", str]:
    """Extract reply context from a replied-to message.

    The replied-to message is ALWAYS treated as CONTEXT — never as the
    user's new message.  The user's actual instruction (``user_text``)
    is the prompt that goes to the AI.

    When replying to a known AI message, the full untruncated AI response
    is injected via ``ReplyContext.ai_content`` so the Prompt Builder can
    include it as high-priority context.

    ``reply_msg`` may carry the message the activation handler already
    fetched for its reply-to-AI check: one request must not issue the same
    Telegram fetch twice. It is only fetched here when the caller has none.

    Returns (user_message, reply_context, error_message).
    On success, error_message is empty. On failure, user_message is empty.
    """
    from backend.ai.conversation.context_builder import ReplyContext
    from backend.ai.media import classify_message

    if reply_msg is _REPLY_UNFETCHED:
        try:
            reply_msg = await event.get_reply_message()
        except Exception as exc:
            logger.warning("AI handler: could not fetch reply message: %s", exc)
            return "", ReplyContext(), f"Could not read the replied message: {exc}"

    if reply_msg is None:
        return "", ReplyContext(), "No replied message found. Reply to a message first."

    # ── Classify media ──
    media_info = classify_message(reply_msg)

    # ── Extract sender info + chat info (parallel — independent network calls) ──
    sender_name = ""
    sender_id = 0
    chat_title = ""
    chat_id = reply_msg.chat_id or 0
    sender_fetch, chat_fetch = await asyncio.gather(
        reply_msg.get_sender(),
        reply_msg.get_chat(),
        return_exceptions=True,
    )
    if isinstance(sender_fetch, BaseException):
        sender_fetch = None
    if isinstance(chat_fetch, BaseException):
        chat_fetch = None
    if sender_fetch is not None:
        try:
            sender_id = getattr(sender_fetch, "id", 0) or 0
            first = getattr(sender_fetch, "first_name", "") or ""
            last = getattr(sender_fetch, "last_name", "") or ""
            sender_name = (f"{first} {last}").strip() or getattr(sender_fetch, "username", "") or ""
        except Exception:
            pass
    if chat_fetch is not None:
        try:
            chat_title = getattr(chat_fetch, "title", "") or getattr(chat_fetch, "username", "") or ""
        except Exception:
            pass

    # ── Timestamp ──
    msg_timestamp = ""
    try:
        from datetime import timezone
        dt = reply_msg.date
        if dt:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            msg_timestamp = dt.isoformat()
    except Exception:
        pass

    # ── Resolve AI message if the replied-to message is a known AI response ──
    # The lookup is chat-scoped: Telegram message ids are only unique inside
    # one chat, so the same id in another chat must resolve independently.
    from backend.ai.context.reply_resolver import get_resolver

    resolved = get_resolver().resolve(reply_msg.id or 0, chat_id=chat_id or 0)

    # ── Recursive reply chain for a NON-AI reply ──
    # The replied-to message may itself be a reply. Walk its reply_to chain
    # once, strictly inside THIS chat, and read at most 15 messages total
    # (the replied-to message included) with one bounded fetch per hop.
    chain_messages: list[Any] = []
    if resolved is None and client is not None and chat_id:
        raw_parent_id = getattr(reply_msg, "reply_to_msg_id", None)
        if (
            isinstance(raw_parent_id, int)
            and raw_parent_id > 0
            and raw_parent_id != (reply_msg.id or 0)
        ):
            chain_messages = await _fetch_reply_chain(
                client,
                chat_id,
                raw_parent_id,
                stop_ids=(int(reply_msg.id or 0),),
                max_messages=_REPLY_CHAIN_MESSAGES - 1,
            )

    reply_chain = _build_reply_chain(chain_messages)

    # The nearest ancestor keeps the existing single-parent fields, so every
    # caller that reads only ``parent_*`` keeps working.
    parent_message_id = 0
    parent_media_type = ""
    parent_text_preview = ""
    parent_timestamp = ""
    if reply_chain:
        nearest = reply_chain[-1]
        parent_message_id = nearest.message_id
        parent_media_type = nearest.media_type
        parent_text_preview = nearest.text
        parent_timestamp = nearest.timestamp

    # ── Determine the user's actual message ──
    # The user_text is what the owner typed after the trigger word.
    # If they only sent the trigger word with no extra text, use a
    # generic continuation prompt — the replied-to message is context,
    # NOT the user's instruction.
    if user_text:
        user_message = user_text
    elif resolved and resolved.content:
        user_message = "Continue. Tell me more about the above."
    elif media_info.is_text and (media_info.text or media_info.caption):
        user_message = "Continue. Tell me more about the above."
    else:
        user_message = "Continue. Tell me more about the above."

    # ── Build reply context ──
    # The replied-to message content goes into ReplyContext, NOT into
    # the user_message.  The Prompt Builder reads ai_content / text_preview
    # from the ReplyContext and injects it as context.
    ai_content = resolved.content if resolved else ""

    reply_ctx = ReplyContext(
        exists=True,
        message_id=reply_msg.id or 0,
        sender_id=sender_id,
        sender_name=sender_name,
        chat_id=chat_id,
        chat_title=chat_title,
        media_type=media_info.media_type,
        text_preview=(media_info.text or media_info.caption or "")[:_REPLY_TEXT_LIMIT],
        timestamp=msg_timestamp,
        parent_message_id=parent_message_id,
        parent_media_type=parent_media_type,
        parent_text_preview=parent_text_preview,
        parent_timestamp=parent_timestamp,
        reply_chain=reply_chain,
        is_ai_message=resolved is not None,
        ai_session_id=resolved.session_id if resolved else "",
        ai_role=resolved.role if resolved else "",
        ai_content=ai_content,
        ai_provider=resolved.provider if resolved else "",
        ai_model=resolved.model if resolved else "",
        ai_timestamp=resolved.timestamp if resolved else "",
    )

    return user_message, reply_ctx, ""


async def _load_telegram_chat_context(client, chat_id, message_id, reply_context,
                                      tz_str: str):
    """Fetch this request's bounded Telegram surrounding-message window ONCE.

    Optional enrichment: the surrounding Telegram messages of the chat the AI
    was triggered in. The snapshot is request-scoped (never persisted, never
    merged into the AI history) and threaded to the Context/Prompt layers
    through the ``AIRequest``. A missing anchor, an unavailable client, a
    Telegram failure, or a timeout all degrade to ``None`` — the AI request
    always proceeds with the context it already had.

    The replied-to message (when this request is a reply) is EXCLUDED from the
    window: it already travels as the higher-fidelity ``ReplyContext``, so the
    same message is never rendered twice.
    """
    from backend.ai.conversation.telegram_context import fetch_telegram_chat_context

    exclude: tuple[int, ...] = ()
    if reply_context is not None and getattr(reply_context, "exists", False):
        ids = [int(getattr(reply_context, "message_id", 0) or 0)]
        parent_id = int(getattr(reply_context, "parent_message_id", 0) or 0)
        if parent_id:
            ids.append(parent_id)
        for ancestor in getattr(reply_context, "reply_chain", ()) or ():
            ancestor_id = int(getattr(ancestor, "message_id", 0) or 0)
            if ancestor_id:
                ids.append(ancestor_id)
        exclude = tuple(dict.fromkeys(ids))

    snapshot = await fetch_telegram_chat_context(
        client, chat_id, message_id, tz_str=tz_str, exclude_message_ids=exclude,
    )
    if snapshot.is_empty:
        return None
    logger.info(
        "TELEGRAM_CHAT_CONTEXT chat_id=%s message_id=%s messages=%d truncated=%s",
        chat_id, message_id, len(snapshot.messages), snapshot.truncated,
    )
    return snapshot


async def _media_type_of(message: Any) -> str:
    """The media label of the TRIGGERING message itself, or empty.

    Pure attribute inspection through the existing classifier — no download, no
    fetch, no network. It only tells the runtime that this request HAS a media
    target; the target itself is resolved from the request's own chat/message
    ids, never from text and never by the model.
    """
    if message is None:
        return ""
    try:
        from backend.ai.media import classify_message
        info = classify_message(message)
    except Exception as exc:  # noqa: BLE001 — classification never breaks a request
        logger.debug("AI handler: media classification failed: %s", exc)
        return ""
    return info.media_type if info.has_media else ""


async def _execute_ai(event, owner_id: int, prompt_text: str, trigger_word: str,
                      tz_str: str, reply_context=None, client=None,
                      config: dict | None = None, request_media_type: str = "") -> None:
    """Execute the AI pipeline and deliver the result via centralized delivery.

    ``trigger_word`` identifies the activation that started the request; the
    reply presentation is renderer-owned and never shows a trigger label.

    ``config`` carries the ``ai_config`` snapshot the handler already read for
    this request (trigger resolution), so the config restore does not read the
    same row twice. ``None`` means "read it in the restore", never "empty".

    A single request id tracks the whole lifecycle, and ``register_end`` runs
    in a ``finally`` block so ``ai_active`` can never leak — whether the
    provider times out, a tool fails, or Telegram delivery raises.
    """
    from backend.ai.session.request import AIRequest
    from backend.ai.conversation.context_builder import ReplyContext

    # Capture the immutable Telegram anchor before config/provider work or
    # any in-place status edit. Delete uses this original message ID as the
    # active-request exclusion and as the boundary for "up to this message".
    request_chat_id = getattr(event, "chat_id", None)
    request_message_id = getattr(getattr(event, "message", None), "id", None)
    # Snapshot the effective interaction mode once for this request from the
    # chat's real auto-delete timer. Active timer -> Default/Edit, disabled ->
    # Replace, unknown/detection failure -> Default/Edit (safe fallback).
    from backend.ai import chat_modes
    try:
        mode_snapshot = await chat_modes.resolve_mode(
            request_chat_id,
            client=client,
            peer=getattr(event, "input_chat", None),
        )
        request_mode = mode_snapshot.get("mode") or chat_modes.MODE_EDIT
    except Exception as exc:  # noqa: BLE001 — a mode read never breaks a request
        logger.warning("AI handler: interaction mode resolve failed: %s", type(exc).__name__)
        request_mode = chat_modes.MODE_EDIT
    if request_mode not in chat_modes.MODES:
        request_mode = chat_modes.MODE_EDIT
    replace_handle = None
    rid = ai_diag.new_request_id()
    ai_diag.register_start(rid, owner_id=owner_id)
    # The trace starts at the Telegram update receipt, so the dispatch work the
    # handler already did is part of the measured request, not a blind spot.
    received_at = ai_latency.take_update_at()
    latency_trace = ai_latency.begin(rid, started_at=received_at)
    if received_at:
        ai_latency.record_stage(
            "telegram_update", (time.perf_counter() - received_at) * 1000.0
        )
    else:
        # No receipt marker (a test harness or a direct call): "not measured"
        # must never look like "measured 0 ms".
        ai_latency.mark_skipped("telegram_update", "no_receipt_marker")
    trace_outcome = "unknown"
    logger.info("AI_REQUEST_START id=%s owner=%d", rid, owner_id)
    logger.info(
        "TELEGRAM_CHAT_RESOLVE id=%s chat_id=%s request_message_id=%s",
        rid, request_chat_id, request_message_id,
    )
    logger.info("AI_EXEC_TRACE request_id=%s stage=telegram_received", rid)

    show_question = _show_question_pref(owner_id, config)
    _PREFETCHED_CONFIG.set(None)
    engine = _get_engine()
    if engine is None:
        trace_outcome = "rejected"
        for skipped in ("config_load", "telegram_context", "ai_engine"):
            ai_latency.mark_skipped(skipped, "no_engine")
        ai_latency.mark_skipped("telegram_delivery", "no_engine")
        try:
            await event.edit(_format_error(prompt_text, "AI engine not available.", show_question))
        except Exception as exc:
            logger.error("AI handler: failed to edit error state (no engine): %s", exc)
        ai_diag.register_end(rid)
        ai_latency.finish(latency_trace, outcome="rejected")
        logger.info("AI_REQUEST_END id=%s", rid)
        return

    sem = _get_concurrency_semaphore()
    try:
        async with ai_latency.stage("semaphore_wait"):
            await asyncio.wait_for(sem.acquire(), timeout=_AI_TIMEOUT)
    except asyncio.TimeoutError:
        trace_outcome = "rejected"
        ai_latency.mark_skipped("ai_engine", "concurrency_limit")
        ai_latency.mark_skipped("telegram_delivery", "concurrency_limit")
        ai_diag.register_end(rid)
        ai_latency.finish(latency_trace, outcome="rejected")
        logger.warning("AI handler: rejecting request id=%s (concurrency limit reached)", rid)
        try:
            await event.edit(_format_error(
                prompt_text,
                "Too many AI requests in progress. Please try again shortly.",
                show_question,
            ))
        except Exception:
            pass
        return

    display_prompt = prompt_text

    try:
        ai_diag.set_stage(rid, "CONFIG_LOAD")
        logger.info("AI_CONFIG_LOAD_START id=%s", rid)
        async with ai_latency.stage("config_load"):
            await _restore_config(owner_id, config=config)
        ai_diag.mark_success("CONFIG_LOAD")
        logger.info("AI_CONFIG_LOAD_END id=%s", rid)

        try:
            pm = engine.provider_manager
            provider_name = pm.get_active_name()
            model = ""
            try:
                model = pm.get_active().config.default_model or ""
            except Exception:
                pass
            logger.info("AI_PROVIDER_RESOLVE id=%s provider=%s model=%s", rid, provider_name, model)
        except Exception as exc:
            logger.debug("AI handler: provider resolve log failed: %s", exc)

        # Stable owner-and-chat identity: one conversation per Telegram chat,
        # so messages from different chats can never share a history.
        session_id = _conversation_session_id(owner_id, request_chat_id)
        # One bounded Telegram read per request, threaded forward as a snapshot;
        # no later layer (ContextBuilder, PromptBuilder, dispatcher, tools,
        # delivery) reads these messages again.
        async with ai_latency.stage("telegram_context") as context_span:
            telegram_context = await _load_telegram_chat_context(
                client, request_chat_id, request_message_id, reply_context, tz_str,
            )
            context_span.add_meta(
                messages=(
                    len(telegram_context.messages)
                    if telegram_context is not None else 0
                )
            )
        request = AIRequest(
            session_id=session_id,
            user_message=prompt_text,
            owner_id=owner_id,
            chat_id=request_chat_id,
            message_id=request_message_id,
            reply_context=reply_context or ReplyContext(),
            telegram_context=telegram_context,
            timezone=tz_str,
            request_id=rid,
            timeout_s=_AI_EXECUTE_TIMEOUT,
            request_media_type=request_media_type,
        )

        # Replace mode: register the request first, obtain a Helper message,
        # and only then remove the original message. Any failure leaves the
        # original untouched and safely falls back to Edit mode.
        if request_mode == chat_modes.MODE_REPLACE:
            from backend.ai import chat_interaction
            replace_handle = await chat_interaction.begin_replace_request(
                owner_id=owner_id,
                chat_id=request_chat_id,
                message_id=request_message_id,
                prompt=prompt_text,
                display_prompt=display_prompt,
                show_question=show_question,
                event=event,
                client=client,
            )
            if replace_handle is None:
                request_mode = chat_modes.MODE_EDIT

        async def _status_callback(status: str) -> None:
            if replace_handle is not None:
                await replace_handle.status(status)
                return
            try:
                from backend.ai.tools.delivery import format_status
                await event.edit(format_status(display_prompt, status, show_question))
            except Exception as exc:
                logger.debug("AI handler: status edit failed: %s", exc)

        if replace_handle is None:
            try:
                await event.edit(_format_thinking(display_prompt, show_question))
            except Exception as exc:
                logger.warning("AI handler: failed to edit thinking state: %s", exc)

        async with ai_latency.stage("ai_engine"):
            result = await asyncio.wait_for(
                engine.execute(request, status_callback=_status_callback),
                timeout=request.timeout_s or _AI_EXECUTE_TIMEOUT,
            )
        result_metadata = result.metadata or {}
        ai_latency.set_meta(
            provider=result.provider or None,
            model=result.model or None,
            provider_calls=int(result_metadata.get("provider_call_count", 0) or 0),
            provider_retries=int(result_metadata.get("retry_count", 0) or 0),
            tool_calls=int(result_metadata.get("tool_call_count", 0) or 0),
            finish_state=str(result_metadata.get("finish_state", "") or None),
            failure_type=str(result_metadata.get("failure_type", "") or None),
        )
        record_event("ai", "execute", 0, "SUCCESS" if result.success else "FAILED",
                     f"provider={result.provider}")

        # Request telemetry is fire-and-forget and writes only the latency
        # columns — it must never rewrite the full AI config or block the
        # response path during normal inference.
        if result.success:
            try:
                from backend.ai.config_store import record_request
                from backend.runtime.task_guard import guarded_create_task
                guarded_create_task(
                    record_request(owner_id, result.latency * 1000),
                    name="ai:record-request",
                )
            except Exception as exc:
                logger.warning("AI handler: scheduling record_request failed: %s", exc)

        if result.success and result.response:
            # ── Natural-language → Taskloom wizard bridge ──
            # A create_task result that could not produce a complete task
            # definition surfaces the EXISTING structured creation wizard
            # instead of only a refusal. The wizard is the same one the direct
            # Taskloom button opens and converges on the same candidate /
            # persistence path; if the panel cannot be sent (helper bot
            # unavailable) the text reply is delivered with an actionable hint.
            wizard_unavailable = False
            wizard = _wizard_signal(result)
            if wizard is not None:
                ai_diag.set_stage(rid, "TASK_WIZARD")
                if await _open_task_wizard(event, client, owner_id, wizard):
                    if replace_handle is not None:
                        await replace_handle.finish_silent()
                    trace_outcome = "success"
                    ai_latency.set_meta(
                        provider_success=True,
                        delivery_confirmed=False,
                        delivery_outcome="skipped",
                    )
                    ai_latency.mark_skipped("telegram_delivery", "task_wizard")
                    ai_diag.mark_success("TASK_WIZARD")
                    logger.info(
                        "AI_EXEC_TRACE request_id=%s stage=task_wizard_opened reason=%s",
                        rid, wizard.get("wizard_reason") or "-",
                    )
                    return
                wizard_unavailable = True
                logger.info(
                    "AI_EXEC_TRACE request_id=%s stage=task_wizard_unavailable "
                    "reason=%s", rid, wizard.get("wizard_reason") or "-",
                )
            # ── Silent delete ──
            # A successful pure-delete execution must not produce any
            # Telegram confirmation: the deletion is the only visible effect.
            # Delivering "Deleted N message(s)..." would be spam, and when
            # the delete removed the request message itself the delivery
            # fallback would even turn it into a brand-new confirmation
            # message. The tool result stays internal (logs, history,
            # telemetry); the request message is reverted to the owner's
            # original text (best effort — it may already be deleted).
            if _is_silent_delete(result):
                tools = ",".join(
                    item.get("tool_name", "")
                    for item in (result.metadata or {}).get("tool_results") or []
                )
                logger.info("AI_DELETE_SILENT id=%s tools=%s", rid, tools)
                logger.info(
                    "AI_EXEC_TRACE request_id=%s stage=delete_silent tools=%s",
                    rid, tools,
                )
                trace_outcome = "success"
                ai_latency.set_meta(
                    provider_success=True,
                    delivery_confirmed=False,
                    delivery_outcome="skipped",
                )
                ai_latency.mark_skipped("telegram_delivery", "silent_delete")
                ai_diag.set_stage(rid, "DELETE_SILENT")
                ai_diag.mark_success("DELETE_SILENT")
                if replace_handle is not None:
                    await replace_handle.finish_silent()
                else:
                    try:
                        await event.edit(display_prompt)
                    except Exception as exc:
                        logger.debug(
                            "AI handler: silent delete revert edit skipped "
                            "(request message likely deleted as part of the "
                            "operation): %s", exc,
                        )
                return
            ai_diag.set_stage(rid, "TELEGRAM_REPLY")
            logger.info("AI_RESPONSE_SEND_START id=%s", rid)
            from backend.ai.tools.delivery import deliver_response, deliver_single_message
            response_text = result.response
            is_media_answer = _is_media_result(result)
            if wizard_unavailable:
                response_text = f"{response_text}\n\n_{_WIZARD_UNAVAILABLE_HINT}_"
            execution_note = _tool_execution_note(result.metadata or {})
            if execution_note:
                response_text = f"{response_text}\n\n{execution_note}"
            # Secondary status under the answer — never a diagnostic block.
            # A fallback recovery gets its own one-line note (the user should
            # know a backup model answered); the optional compact per-request
            # telemetry line follows the owner's preference (off by default).
            # Neither ever invents numbers: the line renders from the
            # normalized execution record and omits unavailable usage.
            from backend.ai.engine.telemetry import compact_telemetry_line, telemetry
            notes: list[str] = []
            if result.metadata.get("fallback_used"):
                notes.append(f"_{sym.OP_REFRESH} Backup model used_")
            if telemetry.get_telemetry_pref(owner_id):
                line = compact_telemetry_line(telemetry.last())
                if line:
                    notes.append(f"_{line}_")
            if notes and not is_media_answer:
                response_text = f"{response_text}\n\n" + "\n".join(notes)
            edit_sources: list[dict[str, str]] = []
            if replace_handle is not None:
                # Replace / Helper Panel: the answer is shown through the Helper
                # Bot; the original message was removed only after the Helper
                # placeholder existed.
                async with ai_latency.stage("telegram_delivery") as delivery_span:
                    delivery_result = await replace_handle.deliver_success(
                        user_message=display_prompt,
                        response_text=response_text,
                        result=result,
                        event=event,
                        client=client,
                        engine=engine,
                    )
                    delivery_span.add_meta(
                        chunks=delivery_result.chunks_delivered,
                        success=bool(delivery_result.success),
                    )
            elif is_media_answer:
                # A media answer is ONE logical result: delivered as ONE
                # controlled response (the complete result attached when it
                # cannot fit one message), never as one message per page.
                from backend.ai import chat_interaction
                edit_sources = chat_interaction.extract_sources(result)
                async with ai_latency.stage("telegram_delivery") as delivery_span:
                    delivery_result = await deliver_single_message(
                        event, display_prompt, response_text, show_question,
                        client=client, notes=tuple(notes),
                    )
                    delivery_span.add_meta(
                        chunks=delivery_result.chunks_delivered,
                        success=bool(delivery_result.success),
                    )
            else:
                # Default/Edit keeps the compact source list in the answer
                # message itself and attaches the shared interaction controls
                # through the Helper companion after delivery.
                from backend.ai import chat_interaction
                edit_sources = chat_interaction.extract_sources(result)
                async with ai_latency.stage("telegram_delivery") as delivery_span:
                    delivery_result = await deliver_response(
                        event, display_prompt, response_text, show_question,
                        sources=edit_sources,
                    )
                    delivery_span.add_meta(
                        chunks=delivery_result.chunks_delivered,
                        success=bool(delivery_result.success),
                    )
            delivery_confirmed = bool(getattr(delivery_result, "success", False))
            delivery_outcome = "confirmed" if delivery_confirmed else "failed"
            synthesis_status = _history_synthesis_status(result)
            ai_latency.set_meta(
                provider_success=True,
                delivery_confirmed=delivery_confirmed,
                delivery_outcome=delivery_outcome,
            )
            if synthesis_status:
                ai_latency.set_meta(
                    synthesis_status=synthesis_status,
                    partial_summary=(synthesis_status == "partial"),
                )
            if replace_handle is None and delivery_result.success:
                try:
                    from backend.ai import chat_interaction
                    await chat_interaction.attach_edit_interaction(
                        owner_id=owner_id,
                        chat_id=request_chat_id,
                        message_id=request_message_id,
                        prompt=prompt_text,
                        display_prompt=display_prompt,
                        show_question=show_question,
                        result=result,
                        sources=edit_sources,
                        response_text=response_text,
                        answer_message_id=request_message_id,
                        client=client,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "AI handler: edit interaction attach failed: %s",
                        type(exc).__name__,
                    )
            trace_outcome = "success" if delivery_result.success else "failed"
            if delivery_result.success:
                ai_diag.mark_success("TELEGRAM_REPLY")
            logger.info(
                "AI_EXEC_TRACE request_id=%s stage=telegram_response success=%s "
                "delivery_confirmed=%s delivery_outcome=%s synthesis_status=%s",
                rid, delivery_result.success, delivery_confirmed,
                delivery_outcome, synthesis_status or "unknown",
            )
            logger.info(
                "AI_RESPONSE_SEND_END id=%s chunks=%d/%d",
                rid, delivery_result.chunks_delivered, delivery_result.total_chunks,
            )
            from backend.ai.context.reply_resolver import get_resolver
            meta = result.metadata or {}
            assistant_message_id = int(
                getattr(getattr(event, "message", None), "id", 0) or 0
            )
            if replace_handle is not None:
                delivered_ids = tuple(getattr(delivery_result, "message_ids", ()) or ())
                assistant_message_id = int(delivered_ids[0]) if delivered_ids else 0
            get_resolver().register(
                telegram_msg_id=assistant_message_id,
                chat_id=int(request_chat_id or 0) or int(getattr(event, "chat_id", 0) or 0),
                session_id=session_id,
                role="assistant",
                content=result.response,
                provider=result.provider,
                model=result.model,
                input_tokens=getattr(result, "prompt_tokens", 0) or 0,
                output_tokens=getattr(result, "completion_tokens", 0) or 0,
                total_tokens=getattr(result, "total_tokens", 0) or 0,
                token_source=str(meta.get("token_source", "") or ""),
                latency_s=float(getattr(result, "latency", 0.0) or 0.0),
                retry_count=int(meta.get("retry_count", 0) or 0),
                fallback_used=bool(meta.get("fallback_used", False)),
            )
        elif result.errors or result.response:
            trace_outcome = "failed"
            ai_latency.set_meta(
                provider_success=False,
                delivery_confirmed=False,
                delivery_outcome="failure_notice",
            )
            ai_latency.mark_skipped("telegram_delivery", "provider_failure")
            logger.info(
                "AI_PROVIDER_FAILURE id=%s provider=%s model=%s",
                rid, result.provider, result.model,
            )
            final_text = _format_failure(
                display_prompt, _failure_notice(result), show_question
            )
            if replace_handle is not None:
                await replace_handle.deliver_failure(
                    notice_text=final_text, result=result, event=event, client=client,
                )
            else:
                try:
                    await event.edit(final_text)
                except Exception as exc:
                    logger.warning("AI handler: failed to edit error response: %s", exc)
                    try:
                        await event.reply(final_text)
                    except Exception:
                        pass
        else:
            trace_outcome = "failed"
            ai_latency.set_meta(
                provider_success=False,
                delivery_confirmed=False,
                delivery_outcome="empty_result",
            )
            ai_latency.mark_skipped("telegram_delivery", "empty_result")
            error_msg = _describe_empty_result(result)
            final_text = _format_error(display_prompt, error_msg, show_question)
            if replace_handle is not None:
                await replace_handle.deliver_failure(
                    notice_text=final_text, result=result, event=event, client=client,
                )
            else:
                try:
                    await event.edit(final_text)
                except Exception as exc:
                    logger.warning("AI handler: failed to edit no-response error: %s", exc)

    except asyncio.TimeoutError:
        trace_outcome = "timeout"
        ai_latency.set_meta(
            provider_success=False,
            delivery_confirmed=False,
            delivery_outcome="timeout",
        )
        ai_latency.mark_skipped("telegram_delivery", "timeout")
        # The module constant, never ``request.timeout_s``: an earlier bounded
        # await in this block can raise TimeoutError before the request object
        # exists.
        trace("AI_TRIGGER_TIMEOUT", owner_id=owner_id, timeout=f"{_AI_EXECUTE_TIMEOUT}s", rid=rid)
        logger.error("AI handler: request timed out after %ss (id=%s)", _AI_EXECUTE_TIMEOUT, rid)
        error_text = _format_error(
            display_prompt,
            f"Request timed out after {int(_AI_EXECUTE_TIMEOUT)} seconds.",
            show_question,
        )
        if replace_handle is not None:
            await replace_handle.deliver_failure(
                notice_text=error_text, event=event, client=client,
            )
        else:
            try:
                await event.edit(error_text)
            except Exception as exc:
                logger.error("AI handler: failed to edit timeout error: %s", exc)

    except asyncio.CancelledError:
        trace_outcome = "cancelled"
        ai_latency.set_meta(
            provider_success=False,
            delivery_confirmed=False,
            delivery_outcome="cancelled",
        )
        raise

    except Exception as exc:
        trace_outcome = "failed"
        ai_latency.set_meta(
            provider_success=False,
            delivery_confirmed=False,
            delivery_outcome="handler_error",
        )
        logger.exception("AI handler error: %s (id=%s)", exc, rid)
        trace("AI_HANDLER_ERROR", error=str(exc))
        error_text = _format_error(display_prompt, _humanize_error(str(exc)), show_question)
        if replace_handle is not None:
            try:
                await replace_handle.deliver_failure(
                    notice_text=error_text, event=event, client=client,
                )
            except Exception:
                logger.exception("AI handler: helper error delivery failed")
        else:
            try:
                await event.edit(error_text)
            except Exception as edit_exc:
                logger.error("AI handler: failed to edit error state: %s", edit_exc)

    finally:
        ai_diag.register_end(rid)
        sem.release()
        ai_latency.finish(latency_trace, outcome=trace_outcome)
        logger.info("AI_REQUEST_END id=%s", rid)


def register(client, owner_id: int, tz_str: str):
    """Register the unified AI activation handler.

    This handler fires on ALL outgoing messages. It detects two activation
    methods:

    METHOD 1 — Trigger Mode (no reply):
      Owner sends "Nova Hello" → trigger "Nova" stripped → prompt = "Hello"
      No reply context is extracted.

    METHOD 2 — Reply-Aware Trigger Mode (message is a reply):
      Owner replies to any message and sends the trigger word, optionally
      with extra text.

      When replying to an AI message:
        - The FULL previous AI response is injected as reply CONTEXT.
        - The user's new text (after the trigger) is the ACTUAL user message.
        - If no extra text, a generic continuation prompt is used.
        - The old AI response is NEVER used as the new user message.

      When replying to a non-AI message:
        - The replied message content is injected as reply context.
        - The user's new text is the user message (or a continuation prompt).

    METHOD 3 — Reply-to-AI Mode (no trigger word needed):
      Owner replies to a known AI message with plain text that does NOT
      start with a trigger word.  The reply is detected BEFORE the trigger
      rejection, so the AI is activated with the full text as the user
      message and the replied-to AI message as context.

    Messages starting with "." (dot commands) are always skipped.
    """

    @client.on(events.NewMessage(outgoing=True))
    async def ai_unified_handler(event):
        ai_latency.begin_update()
        if not is_owner(event, owner_id):
            return

        raw_text = event.raw_text or ""
        if not raw_text:
            return

        if raw_text.startswith("."):
            return

        words = raw_text.split(None, 1)
        if not words:
            return

        first_word = words[0]
        remaining = words[1].strip() if len(words) > 1 else ""

        trigger_en, trigger_fa, config_snapshot = await _load_triggers(owner_id)
        _PREFETCHED_CONFIG.set(config_snapshot)
        trigger_matched = False
        if trigger_en or trigger_fa:
            from backend.ai.config_store import match_trigger
            trigger_matched = match_trigger(first_word, trigger_en, trigger_fa)

        is_reply = bool(getattr(event, "is_reply", False))

        # ── Detect reply to a known AI message ──
        # This check happens BEFORE the trigger rejection so that replying
        # to an AI message with plain text (no trigger word) still activates
        # the AI.  The replied AI message becomes context and the user's
        # full text becomes the prompt.
        reply_to_ai = False
        # Fetched ONCE for the whole request: the reply-to-AI sniff below and
        # the reply-context extraction use the SAME Telegram object instead of
        # re-issuing the fetch.
        reply_message: Any = _REPLY_UNFETCHED
        if is_reply:
            from backend.ai.context.reply_resolver import get_resolver
            try:
                reply_message = await event.get_reply_message()
                if reply_message is not None:
                    resolved = get_resolver().resolve(
                        reply_message.id or 0,
                        chat_id=getattr(reply_message, "chat_id", 0) or 0,
                    )
                    if resolved is not None:
                        reply_to_ai = True
            except Exception as exc:
                logger.warning("AI handler: reply-to-AI check failed: %s", exc)
                reply_message = _REPLY_UNFETCHED

        if not trigger_matched and not reply_to_ai:
            # DEBUG only: every outgoing message reaches this handler, so an
            # INFO line here would drown the Render stream. With LOG_LEVEL=DEBUG
            # it answers "did the AI path even run for this message?".
            logger.debug("AI_ACTIVATION_SKIPPED reason=no_trigger_match")
            return

        # Determine the actual user message and trigger label
        if trigger_matched:
            trigger_label = first_word
            user_text = remaining
        else:
            trigger_label = "AI"
            user_text = raw_text

        # ── Reply-Aware Mode: message is a reply ──
        if is_reply:
            trace("AI_TRIGGER_MATCHED", trigger=trigger_label, mode="reply",
                  reply_to_ai=reply_to_ai)
            user_message, reply_ctx, error_msg = await _extract_reply_context(
                event, client, user_text, reply_msg=reply_message
            )

            if error_msg:
                try:
                    await event.edit(
                        _format_error(user_text, error_msg, _show_question_pref(owner_id, config_snapshot))
                    )
                except Exception as exc:
                    logger.warning("AI handler: failed to edit reply error: %s", exc)
                return

            await _execute_ai(
                event, owner_id, user_message, trigger_label, tz_str,
                reply_context=reply_ctx, client=client, config=config_snapshot,
            )
            return

        # ── Trigger Mode: no reply, must have remaining text ──
        if not user_text:
            logger.debug(
                "AI_ACTIVATION_SKIPPED reason=no_prompt_text trigger=%s",
                trigger_label,
            )
            return

        trace("AI_TRIGGER_MATCHED", trigger=trigger_label, mode="trigger")
        # An owner-authored request on a message that CARRIES media (e.g. a file
        # with the caption "این رو خلاصه کن") is a deterministic media request:
        # the triggering message is the target. A caption-less media message
        # never reaches here — the empty ``raw_text`` guard above returns first,
        # exactly as before.
        await _execute_ai(
            event, owner_id, user_text, trigger_label, tz_str,
            client=client, config=config_snapshot,
            request_media_type=await _media_type_of(getattr(event, "message", None)),
        )
