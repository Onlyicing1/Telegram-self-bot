"""
Inline Engine — the core of the Inline Mode architecture.

The helper bot answers InlineQuery events by generating panel results.
The self-bot triggers inline mode via client.inline_query(bot_username, query)
and auto-sends the first result.
"""
import asyncio
import base64
import logging
import struct
import time
from typing import Awaitable, Callable, Any

from telethon import events, types

from backend.bot.handlers.guard import is_owner
from backend.helper.context import truncate_callback_data
from backend.helper.panel_render import _to_inline_rows, _normalize_row

logger = logging.getLogger(__name__)

InlineResultBuilder = Callable[[events.InlineQuery.Event, str], Awaitable[list]]

_builders: dict[str, InlineResultBuilder] = {}
_self_client = None
_helper_client_ref: Any = None
_helper_username: str = ""
_helper_id: int = 0
_owner_id: int = 0

#: The honest "the bot answered, but with nothing" reason. Exposed so a caller
#: can tell an empty answer apart from a failed query WITHOUT matching prose.
INLINE_ZERO_RESULTS_REASON = "the helper returned zero results for this query"


def set_self_client(client) -> None:
    global _self_client
    _self_client = client


def get_self_client():
    """Return the self-bot client (set during startup)."""
    return _self_client


def set_helper_client_ref(client) -> None:
    global _helper_client_ref
    _helper_client_ref = client


def set_helper_username(username: str) -> None:
    global _helper_username
    username = username.lstrip("@") if username else ""
    _helper_username = username
    if username:
        logger.info("[HELPER] username set to @%s", username)
    else:
        logger.warning("[HELPER] username set to empty — inline mode will fail")


def set_helper_id(helper_id: int) -> None:
    global _helper_id
    _helper_id = helper_id or 0
    if helper_id:
        logger.info("[HELPER] id set to %s", helper_id)


def set_owner_id(owner_id: int) -> None:
    global _owner_id
    _owner_id = owner_id


def get_helper_username() -> str:
    return _helper_username


def get_helper_id() -> int:
    return _helper_id


def get_owner_id() -> int:
    return _owner_id


def _to_keyboard_button_rows(rows: list) -> list:
    """Convert any button rows (tuples OR TLObjects) into KeyboardButtonRow TLObjects."""
    return _to_inline_rows(rows) if rows else []


def _sanitize_results(results: list) -> list:
    """Ensure every result and its reply_markup contain only valid TLObjects."""
    for r in results:
        msg = getattr(r, "send_message", None)
        if msg is None:
            continue
        rm = getattr(msg, "reply_markup", None)
        if rm is not None and hasattr(rm, "rows") and rm.rows:
            rm.rows = _to_keyboard_button_rows(rm.rows)
    return results


#: The Telegram errors that mean the MEDIA RESULT ITSELF was refused (an empty
#: or unusable thumbnail/content/document, invalid media or file reference, or
#: a caption Telegram will not attach). Only these may fall back to the
#: preserved text panel; any other RPC failure keeps its existing honest
#: failure path.
_MEDIA_RESULT_ERRORS = frozenset({
    "PhotoThumbUrlEmptyError",
    "PhotoContentUrlEmptyError",
    "PhotoContentTypeInvalidError",
    "PhotoExtInvalidError",
    "PhotoInvalidDimensionsError",
    "PhotoSaveFileInvalidError",
    "PhotoFileMissingError",
    "PhotoInvalidError",
    "VideoContentTypeInvalidError",
    "DocumentInvalidError",
    "FileReferenceExpiredError",
    "FileReferenceInvalidError",
    "FileReferenceTimeoutError",
    "FileIdInvalidError",
    "MediaEmptyError",
    "MediaInvalidError",
    "WebpageMediaEmptyError",
    "MediaCaptionTooLongError",
})


def is_media_result_rejection(exc: BaseException) -> bool:
    """Whether ``exc`` is Telegram refusing the composed MEDIA result itself.

    Deliberately narrow: a known photo/media RPC error, or an ``RPCError`` whose
    own text names a photo/thumbnail. A network, auth, flood-wait or unrelated
    server error is NOT a media rejection and must never be presented as one.
    """
    if type(exc).__name__ in _MEDIA_RESULT_ERRORS:
        return True
    try:
        from telethon.errors import RPCError
    except Exception:  # pragma: no cover - telethon is a pinned dependency
        return False
    if not isinstance(exc, RPCError):
        return False
    text = (str(exc) or "").upper()
    return any(
        token in text
        for token in ("THUMB", "PHOTO", "VIDEO", "FILE_REFERENCE")
    )


def text_fallback_results(results: list) -> list:
    """The preserved TEXT results, with web-page previews suppressed.

    Used only when Telegram refused the composed media result (photo or video):
    the panel text and its inline keyboard are handed over unchanged, no
    Appearance URL can be present (none is ever composed into text), and no
    card is requested.
    """
    fallback: list = []
    for result in results or []:
        message = getattr(result, "send_message", None)
        if message is not None and hasattr(message, "no_webpage"):
            message.no_webpage = True
        fallback.append(result)
    return fallback


def register_inline_builder(query_key: str, builder: InlineResultBuilder) -> None:
    _builders[query_key] = builder


def get_inline_builder(query_key: str) -> InlineResultBuilder | None:
    return _builders.get(query_key)


#: The helper bot's OWN record of the last answer it submitted, per query key.
#:
#: ``event.answer`` returns only a boolean, so without this the self-side flow
#: can see WHAT Telegram stored (``getInlineBotResults``) but never WHAT the bot
#: actually handed over (``setInlineBotResults``) — and those are two different
#: facts. Bounded by construction: a key is only ever recorded for a REGISTERED
#: builder, so this mapping cannot grow with query input, and an entry holds a
#: handful of scalars.
_last_answers: dict[str, dict[str, Any]] = {}


def _empty_answer_record() -> dict[str, Any]:
    """The "this bot submitted nothing we know of" record — every key present."""
    return {
        "recorded": False,
        "at": None,
        "ok": None,
        "error": "",
        "result_count": None,
        "custom_emoji_count": None,
        "document_ids": [],
    }


def _count_custom_emoji(results: Any) -> tuple[int, list[int]]:
    """The custom-emoji ENTITIES one answer carries — never a visible glyph."""
    count = 0
    document_ids: list[int] = []
    for result in results or []:
        message = getattr(result, "send_message", None)
        for entity in getattr(message, "entities", None) or []:
            document_id = getattr(entity, "document_id", None)
            if not isinstance(document_id, int) or isinstance(document_id, bool):
                continue
            count += 1
            if len(document_ids) < 32:
                document_ids.append(document_id)
    return count, document_ids


def record_inline_answer(
    query_key: str, results: Any, *, ok: bool, error: str = ""
) -> None:
    """Record what THIS bot's answer to one inline query carried.

    Called for a registered query key right around ``event.answer``: ``ok``
    states whether the submission completed without raising, and the counts
    describe the payload the bot built (not what Telegram kept).
    """
    if not isinstance(query_key, str) or not query_key:
        return
    count, document_ids = _count_custom_emoji(results)
    _last_answers[query_key] = {
        "at": time.monotonic(),
        "ok": bool(ok),
        "error": error or "",
        "result_count": len(results or []),
        "custom_emoji_count": count,
        "document_ids": document_ids,
    }


def last_inline_answer(query_key: str, *, since: float | None = None) -> dict[str, Any]:
    """The recorded answer for ONE query key — every key present.

    ``since`` is a monotonic timestamp taken BEFORE the query was issued, so a
    caller that needs evidence for ONE attempt does not read an answer that
    belongs to an earlier one: anything recorded before that moment is reported
    as not recorded.
    """
    record = _last_answers.get(query_key)
    if not isinstance(record, dict):
        return _empty_answer_record()
    if since is not None and record.get("at", 0) < since:
        return _empty_answer_record()
    return {"recorded": True, **record}


def inline_unavailable_reason() -> str:
    """Why the inline query cannot be issued at all — ``""`` means it can.

    The same three-way diagnosis :func:`trigger` has always logged, exposed
    as a string so a caller that drives the two halves itself reports the
    SAME honest reason instead of a generic failure.
    """
    if _helper_username:
        return ""
    from backend.helper import client as helper_client_mod
    if not helper_client_mod.is_available():
        return "the helper bot is not connected"
    if not _helper_id:
        return (
            "the helper username is empty and the helper id is 0 — GetMe likely "
            "failed during helper startup"
        )
    return (
        f"the helper account has no public username (id={_helper_id}) — inline "
        "mode requires a @username set via BotFather or Telegram settings"
    )


async def query_results(self_client, chat_id: int, query: str) -> tuple[Any, str]:
    """The ``getInlineBotResults`` half of :func:`trigger`.

    Returns ``(results, "")`` — the server's stored results for this query —
    or ``(None, honest_reason)``. Exposed so a caller that must inspect what
    Telegram actually kept in the returned result (before the user sends it)
    drives the SAME query the panels drive, instead of a second inline path.
    """
    reason = inline_unavailable_reason()
    if reason:
        if not _helper_username:
            logger.error("[PANEL] trigger: cannot start inline — %s", reason)
        return None, reason
    try:
        results = await self_client.inline_query(_helper_username, query, entity=chat_id)
    except Exception as exc:
        logger.error("trigger: exception for query '%s': %s", query, exc)
        return None, f"the inline query raised {type(exc).__name__}: {exc}"
    if not results:
        logger.warning("trigger: helper returned zero results for query '%s'", query)
        return None, INLINE_ZERO_RESULTS_REASON
    return results, ""


async def click_result(self_client, chat_id: int, result) -> tuple[Any, str]:
    """The ``sendInlineBotResult`` half of :func:`trigger`.

    Sends ONE already-fetched result (the user account is the sender and
    Telegram stamps ``via_bot_id``). Returns ``(message, "")`` or
    ``(None, honest_reason)``.
    """
    try:
        msg = await result.click(chat_id)
    except Exception as exc:
        logger.error("trigger: exception for click: %s", exc)
        return None, f"the inline send raised {type(exc).__name__}: {exc}"
    if msg is None:
        logger.warning("trigger: click() returned None")
        return None, "the inline send returned no message"
    return msg, ""


async def trigger(self_client, chat_id: int, query: str) -> tuple[bool, int, int, str]:
    """Trigger inline mode and auto-send the first result.

    Returns (success, chat_id, msg_id, inline_message_id).
    msg_id is 0 on failure. inline_message_id is "" when not applicable.
    """
    results, reason = await query_results(self_client, chat_id, query)
    if results is None:
        return False, chat_id, 0, ""
    first = results[0]
    media_type = getattr(first, "type", "") in ("photo", "video", "document", "gif")
    msg, reason = await click_result(self_client, chat_id, first)
    if msg is None and media_type:
        logger.warning(
            "[PANEL] trigger stage=media_click_failed query='%s' type=%s reason='%s' — retrying with fallback",
            query, getattr(first, "type", ""), reason,
        )
        try:
            from backend.services import appearance_service

            if getattr(first, "type", "") == "video":
                appearance_service.invalidate_video_delivery()
                appearance_service.schedule_video_repair()
        except Exception:  # noqa: BLE001 — retry must still run
            pass
        retry_results, retry_reason = await query_results(self_client, chat_id, query)
        if retry_results:
            msg, reason = await click_result(self_client, chat_id, retry_results[0])
        else:
            reason = retry_reason or reason
    if msg is None:
        try:
            from backend.services import appearance_service

            if getattr(first, "type", "") == "video":
                appearance_service.schedule_video_repair()
        except Exception:  # noqa: BLE001 — failure is already reported
            pass
        return False, chat_id, 0, ""
    msg_id = getattr(msg, "id", 0) or 0
    msg_chat_id = getattr(msg, "chat_id", 0) or chat_id
    inline_msg_id = getattr(msg, "inline_message_id", None) or ""
    peer_id = None
    try:
        peer = getattr(msg, "peer_id", None)
        if peer is not None:
            peer_id = str(peer)
    except Exception:
        pass
    logger.info(
        "[PANEL] TRIGGER RESULT query='%s' click_chat_id=%s "
        "msg_chat_id=%s msg_id=%s entity_chat_id=%s "
        "inline_message_id=%s peer_id=%s",
        query, chat_id,
        msg_chat_id, msg_id, chat_id,
        inline_msg_id, peer_id,
    )
    if not msg_id:
        logger.warning("trigger: click() returned message with id=0")
    return True, msg_chat_id, msg_id, inline_msg_id


#: Pending Replace requests waiting for Telegram's inline identity. Keyed by the
#: exact query text (which contains the request id) and the choosing user id.
#: Each entry is removed by its caller in a finally block.
_inline_send_waiters: dict[tuple[str, int], asyncio.Future] = {}


def pack_inline_message_id(inline_id: Any) -> str:
    """Serialize an InputBotInlineMessageID into one bounded string."""
    if isinstance(inline_id, types.InputBotInlineMessageID64):
        try:
            raw = struct.pack(
                "<iqiq",
                int(inline_id.dc_id), int(inline_id.owner_id),
                int(inline_id.id), int(inline_id.access_hash),
            )
        except (TypeError, ValueError, struct.error):
            return ""
    elif isinstance(inline_id, types.InputBotInlineMessageID):
        try:
            raw = struct.pack(
                "<iqq", int(inline_id.dc_id), int(inline_id.id),
                int(inline_id.access_hash),
            )
        except (TypeError, ValueError, struct.error):
            return ""
    else:
        return ""
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def unpack_inline_message_id(value: Any) -> Any | None:
    """Rebuild the TL identifier stored by :func:`pack_inline_message_id`."""
    if not isinstance(value, str) or not value or len(value) > 128:
        return None
    padded = value + "=" * (-len(value) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception:
        return None
    try:
        if len(raw) == 20:
            dc_id, msg_id, access_hash = struct.unpack("<iqq", raw)
            return types.InputBotInlineMessageID(
                dc_id=dc_id, id=msg_id, access_hash=access_hash,
            )
        if len(raw) == 24:
            dc_id, owner_id, msg_id, access_hash = struct.unpack("<iqiq", raw)
            return types.InputBotInlineMessageID64(
                dc_id=dc_id, owner_id=owner_id, id=msg_id,
                access_hash=access_hash,
            )
    except (ValueError, struct.error):
        return None
    return None


def inline_message_message_id(inline_id: Any) -> int:
    """The chat message id encoded in an InputBotInlineMessageID."""
    if isinstance(inline_id, types.InputBotInlineMessageID64):
        return int(getattr(inline_id, "id", 0) or 0)
    if isinstance(inline_id, types.InputBotInlineMessageID):
        try:
            msg_id, _peer_id = struct.unpack(
                "<ii", struct.pack("<q", int(getattr(inline_id, "id", 0) or 0)),
            )
            return int(msg_id)
        except (TypeError, ValueError, struct.error):
            return 0
    return 0


def expect_inline_send(query: str, owner_id: int) -> asyncio.Future:
    """Register the waiter BEFORE the inline result is clicked."""
    key = (str(query or ""), int(owner_id or 0))
    previous = _inline_send_waiters.pop(key, None)
    if previous is not None and not previous.done():
        previous.cancel()
    waiter = asyncio.get_running_loop().create_future()
    _inline_send_waiters[key] = waiter
    return waiter


def discard_inline_send_waiter(
    query: str, owner_id: int, waiter: asyncio.Future | None,
) -> None:
    key = (str(query or ""), int(owner_id or 0))
    if waiter is not None and _inline_send_waiters.get(key) is waiter:
        _inline_send_waiters.pop(key, None)
    if waiter is not None and not waiter.done():
        waiter.cancel()


def handle_bot_inline_send(
    update: Any, *, owner_id: int | None = None,
) -> bool:
    """Capture updateBotInlineSend.msg_id for the exact pending query/owner.

    Telegram sends this update to the inline bot when the owner's client sends
    one of its results. ``msg_id`` exists only when the result carried an
    inline keyboard; it is the InputBotInlineMessageID needed for
    messages.editInlineBotMessage. Nothing is guessed from chat/message ids.
    """
    if not isinstance(update, types.UpdateBotInlineSend):
        return False
    query = str(getattr(update, "query", "") or "")
    user_id = int(getattr(update, "user_id", 0) or 0)
    if owner_id is not None and user_id != int(owner_id):
        logger.warning(
            "[INLINE_SEND] ignored update from non-owner user=%s query='%s'",
            user_id, query[:80],
        )
        return False
    inline_id = getattr(update, "msg_id", None)
    if not isinstance(
        inline_id, (types.InputBotInlineMessageID, types.InputBotInlineMessageID64)
    ):
        logger.warning(
            "[INLINE_SEND] update carried no inline message id query='%s' user=%s",
            query[:80], user_id,
        )
        return False
    waiter = _inline_send_waiters.get((query, user_id))
    if waiter is None or waiter.done():
        logger.info(
            "[INLINE_SEND] no pending request for query='%s' user=%s",
            query[:80], user_id,
        )
        return False
    waiter.set_result(inline_id)
    logger.info(
        "[INLINE_SEND] captured inline identity query='%s' user=%s msg=%s",
        query[:80], user_id, inline_message_message_id(inline_id),
    )
    return True


def register_inline_handler(helper_client, owner_id: int) -> None:
    """Wire the InlineQuery handler onto the helper bot client."""
    set_helper_client_ref(helper_client)

    # Registered before the InlineQuery router so existing callers that read
    # the last registered handler still see the inline router.
    @helper_client.on(events.Raw(types.UpdateBotInlineSend))
    async def _inline_send_capture(update):
        try:
            handle_bot_inline_send(update, owner_id=_owner_id or None)
        except Exception:
            logger.exception("[INLINE_SEND] capture failed")

    @helper_client.on(events.InlineQuery())
    async def _inline_router(event):
        if not is_owner(event, owner_id):
            try:
                await event.answer([])
            except Exception:
                pass
            return

        raw_query = event.text.strip()
        if not raw_query:
            try:
                await event.answer([])
            except Exception:
                pass
            return

        parts = raw_query.split(":", 1)
        panel_id = parts[0]
        extra = parts[1] if len(parts) > 1 else ""

        builder = get_inline_builder(panel_id)
        if builder is None:
            try:
                await event.answer([])
            except Exception:
                pass
            return

        built: list = []
        text_results: list = []
        media_attempted = False
        try:
            built = await builder(event, extra)
            built = _sanitize_results(built)
            # Preserve the panel's own TEXT results BEFORE the optional media
            # composition, so a photo Telegram refuses can still be delivered
            # as the ordinary text panel instead of an empty answer.
            text_results = list(built)
            # The initial panel is an inline result, so it never passes through
            # the callback boundary: the Appearance layer is applied HERE, with
            # the SAME composition later edits use.
            try:
                from backend.services import appearance_service

                composed = await appearance_service.apply_to_inline_results(
                    panel_id, extra, built
                )
                media_attempted = appearance_service.contains_media_result(composed)
                built = composed
            except Exception as exc:  # noqa: BLE001 — never break a panel render
                logger.warning("appearance: inline composition skipped: %s", exc)
                media_attempted = False
                built = text_results
            built = _sanitize_results(built)
            try:
                await event.answer(built)
            except Exception as exc:
                if not media_attempted or not is_media_result_rejection(exc):
                    raise
                # A failed SetInlineBotResults stored nothing for this query, so
                # answering the SAME query again with the preserved text results
                # is safe — and it is the only thing that keeps the menu
                # available when Telegram refuses the optional photo.
                logger.warning(
                    "[INLINE] media result rejected for panel '%s' (%s) — "
                    "answering with the preserved text panel",
                    panel_id, type(exc).__name__,
                )
                media_is_video = any(
                    getattr(r, "type", "") == "video" for r in built
                )
                fallback = text_fallback_results(text_results)
                appearance_module = None
                if media_is_video:
                    try:
                        from backend.services import appearance_service as appearance_module

                        appearance_module.invalidate_video_delivery()
                        appearance_module.note_built(panel_id, ("text", ""))
                        composed = await appearance_module.apply_to_inline_results(
                            panel_id, extra, text_results
                        )
                        fallback = text_fallback_results(_sanitize_results(composed))
                    except Exception:  # noqa: BLE001 — fallback must still answer
                        fallback = text_fallback_results(text_results)
                await event.answer(fallback)
                record_inline_answer(
                    panel_id,
                    fallback,
                    ok=False,
                    error=(
                        f"media delivery failed ({type(exc).__name__}); "
                        "the panel was delivered as text"
                    ),
                )
                if media_is_video and appearance_module is not None:
                    try:
                        appearance_module.schedule_video_repair()
                    except Exception:  # noqa: BLE001 — refresh is best effort
                        pass
            else:
                record_inline_answer(panel_id, built, ok=True)
        except Exception as exc:
            logger.exception("Inline router error for panel '%s'", panel_id)
            record_inline_answer(
                panel_id,
                built,
                ok=False,
                error=f"the answer raised {type(exc).__name__}: {exc}",
            )
            try:
                await event.answer([])
            except Exception:
                pass


def make_result(
    title: str,
    description: str = "",
    panel_id: str = "",
    extra: str = "",
    buttons: list | None = None,
    query_id: int = 0,
) -> types.InputBotInlineResult:
    """Build a single InputBotInlineResult. Accepts tuples OR Button objects."""
    body_text = title
    if description:
        body_text = f"{title}\n\n{description}"

    if buttons is None:
        buttons = []

    msg = types.InputBotInlineMessageText(
        message=body_text,
        reply_markup=types.ReplyInlineMarkup(rows=_to_keyboard_button_rows(buttons)) if buttons else None,
    )

    return types.InputBotInlineResult(
        id="0",
        type="article",
        title=title.split("\n")[0][:255] if title else "LifeOS",
        send_message=msg,
    )


def make_button_rows(buttons_data: list) -> list:
    """Convert any button layout into KeyboardButtonRow TLObjects."""
    return _to_keyboard_button_rows(buttons_data)
