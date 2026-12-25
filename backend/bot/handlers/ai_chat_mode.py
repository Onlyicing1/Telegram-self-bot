"""Per-chat AI interaction mode panels and callbacks.

All callbacks go through the existing helper callback router and panel/action
registries. Helper-response callbacks are bound to the exact request id and
click chat; the runtime validates both before changing anything.
"""
from __future__ import annotations

import logging
from typing import Any

from backend.ai import chat_interaction, chat_modes
from backend.helper import (
    InlinePanelBuilder,
    register_action,
    register_inline_builder,
    register_panel,
    render,
)
from backend.helper import symbols as sym

logger = logging.getLogger(__name__)

_PAGE_SIZE = 8


def _nav_buttons(builder: InlinePanelBuilder) -> None:
    builder.add_buttons(
        (sym.label(sym.OP_BACK, "Back"), "panel:_nav:back"),
        (sym.label(sym.OP_HOME, "Home"), "panel:_nav:home"),
    )


def _valid_chat_id(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    try:
        return int(value) != 0
    except (TypeError, ValueError):
        return False


def _chat_title_from_event(event: Any) -> str:
    chat = getattr(event, "chat", None)
    if chat is None:
        return ""
    title = getattr(chat, "title", None) or getattr(chat, "username", None)
    if not title:
        first = getattr(chat, "first_name", "") or ""
        last = getattr(chat, "last_name", "") or ""
        title = f"{first} {last}".strip()
    return str(title or "")[:chat_modes.MAX_TITLE_CHARS]


def _chat_label(chat_id: int) -> str:
    title = chat_modes.chat_title(chat_id)
    if title:
        return f"{title} (`{chat_id}`)"
    return f"`{chat_id}`"


def _callback_message_id(event: Any) -> int:
    value = getattr(event, "message_id", None)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    query = getattr(event, "query", None)
    raw = getattr(query, "msg_id", None)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return 0


def _mode_description() -> str:
    return "\n".join([
        f"{sym.OP_EDIT} **Edit / Standard** — keep the current reply behavior.",
        f"{sym.OP_CHAT} **Replace / Helper Panel** — register the request, send one Working inline message, remove the original message, and edit that same message into the final answer.",
        f"{sym.PANEL_HEADING} **Hybrid / Companion Panel** — keep the original message and normal answer; the Helper Bot adds source and control buttons.",
    ])


async def _chat_modes_overview(
    page: int = 0, notice: str = "",
) -> tuple[str, str, list]:
    await chat_modes.ensure_loaded()
    default = chat_modes.resolve_cached(0)["default"]
    configured = chat_modes.list_configured_chats()
    total = len(configured)
    pages = max(1, (total + _PAGE_SIZE - 1) // _PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    start = page * _PAGE_SIZE
    page_items = configured[start:start + _PAGE_SIZE]

    lines = ["**Interaction Modes**", ""]
    if notice:
        lines.insert(0, f"{notice}\n")
    lines.append(f"Global default · {chat_modes.mode_label(default, long=True)}")
    lines.append("")
    lines.append(_mode_description())
    lines.append("")
    lines.append(f"Configured chats · {total}")
    if not page_items:
        lines.append("_No per-chat overrides yet._")
    for item in page_items:
        label = item["title"] or f"Chat {item['chat_id']}"
        lines.append(
            f"{sym.BULLET} {label} (`{item['chat_id']}`) · {chat_modes.mode_label(item['mode'])}"
        )

    builder = InlinePanelBuilder()
    builder.add_row(
        sym.label(sym.OP_CHAT, "This chat's mode…"),
        "action:ai_chat_modes_current",
    )
    for mode in chat_modes.MODES:
        mark = sym.STATE_COMPLETED if default == mode else sym.SELECT_EMPTY
        builder.add_row(
            f"{mark} Set global default: {chat_modes.mode_label(mode)}",
            f"action:ai_chat_set_default:{mode}",
        )
    for item in page_items:
        label = item["title"] or f"Chat {item['chat_id']}"
        builder.add_row(
            f"{sym.OP_MANAGE} {label} · {chat_modes.mode_label(item['mode'])}",
            f"panel:ai_chat_mode:{item['chat_id']}",
        )
    if pages > 1:
        nav = []
        if page > 0:
            nav.append((
                sym.label(sym.OP_PREV, "Prev"),
                f"panel:ai_chat_modes:page:{page - 1}",
            ))
        nav.append((f"{page + 1}/{pages}", f"panel:ai_chat_modes:page:{page}"))
        if page < pages - 1:
            nav.append((
                sym.label(sym.OP_NEXT, "Next"),
                f"panel:ai_chat_modes:page:{page + 1}",
            ))
        builder.add_buttons(*nav)
    _nav_buttons(builder)
    return "Interaction Modes", "\n".join(lines), builder.build()


async def _chat_mode_view(
    chat_id: int, notice: str = "", *, from_settings: bool = False,
) -> tuple[str, str, list]:
    await chat_modes.ensure_loaded()
    info = chat_modes.resolve_cached(chat_id)
    lines = [
        "**Chat interaction mode**",
        "",
        f"Chat: {_chat_label(chat_id)}",
        f"Global default: {chat_modes.mode_label(info['default'])}",
        f"This chat: {chat_modes.mode_label(info['override'] or chat_modes.MODE_INHERIT)}",
        f"Effective: {chat_modes.mode_label(info['mode'], long=True)}",
        "",
        "_Changes apply to later requests only. An active request keeps its snapshot._",
    ]
    if notice:
        lines.insert(0, f"{notice}\n")
    builder = InlinePanelBuilder()
    for mode in chat_modes.MODES:
        mark = sym.STATE_COMPLETED if info["override"] == mode else sym.SELECT_EMPTY
        builder.add_row(
            f"{mark} {chat_modes.mode_label(mode, long=True)}",
            f"action:ai_chat_set_mode:{chat_id}:{mode}",
        )
    inherit_mark = (
        sym.STATE_COMPLETED if not info["override"] else sym.SELECT_EMPTY
    )
    builder.add_row(
        f"{inherit_mark} Inherit / Default",
        f"action:ai_chat_set_mode:{chat_id}:inherit",
    )
    if from_settings:
        builder.add_row(
            sym.label(sym.OP_MANAGE, "Manage configured chats"),
            "panel:ai_chat_modes",
        )
        builder.add_row(
            sym.label(sym.OP_BACK, "Back to AI settings"),
            "panel:ai_settings",
        )
    else:
        builder.add_row(
            sym.label(sym.OP_BACK, "Back to configured chats"),
            "panel:ai_chat_modes",
        )
        _nav_buttons(builder)
    return "Chat interaction mode", "\n".join(lines), builder.build()


async def _ai_chat_modes_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    page = 0
    text = (extra or "").strip()
    if text.startswith("page:"):
        try:
            page = int(text[5:])
        except ValueError:
            page = 0
    return await _chat_modes_overview(page=page)


async def _ai_chat_modes_inline_builder(event, extra: str) -> list:
    result = await _ai_chat_modes_panel_handler(event, extra)
    if result is None:
        return [render("Interaction Modes", "Error.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


async def _ai_chat_mode_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    raw = (extra or "").strip()
    if not _valid_chat_id(raw):
        return "Chat interaction mode", f"{sym.STATE_FAILED} Unknown chat.", []
    chat_id = int(raw)
    await chat_modes.ensure_loaded()
    configured = {item["chat_id"] for item in chat_modes.list_configured_chats()}
    if chat_id not in configured:
        return (
            "Chat interaction mode",
            f"{sym.STATE_FAILED} This chat has no stored override.",
            [[_back_button("Back to configured chats", "panel:ai_chat_modes")]],
        )
    return await _chat_mode_view(chat_id)


def _back_button(label: str, data: str):
    from backend.helper.panel_render import _callback
    from backend.helper.styles import PRIMARY
    return _callback(label, data, PRIMARY)


async def _ai_chat_mode_inline_builder(event, extra: str) -> list:
    result = await _ai_chat_mode_panel_handler(event, extra)
    if result is None:
        return [render("Chat interaction mode", "Error.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


async def _ai_chat_modes_current_action(event, extra: str, chat_id: int):
    if not _valid_chat_id(chat_id):
        return "Chat interaction mode", f"{sym.STATE_FAILED} Unknown chat.", []
    return await _chat_mode_view(int(chat_id), from_settings=True)


async def _ai_chat_set_default_action(event, extra: str, chat_id: int):
    mode = chat_modes.normalize_mode(extra)
    if mode not in chat_modes.MODES:
        return await _chat_modes_overview(
            notice=f"{sym.STATE_FAILED} Unknown mode."
        )
    ok, detail = await chat_modes.set_default(mode)
    notice = (
        f"{sym.OP_SAVE} Global default · {detail}"
        if ok else f"{sym.STATE_FAILED} {detail}"
    )
    return await _chat_modes_overview(notice=notice)


async def _ai_chat_set_mode_action(event, extra: str, chat_id: int):
    parts = (extra or "").split(":", 1)
    if len(parts) != 2 or not _valid_chat_id(parts[0]):
        return await _chat_modes_overview(
            notice=f"{sym.STATE_FAILED} Unknown chat or mode."
        )
    target_chat = int(parts[0])
    mode = chat_modes.normalize_mode(parts[1], allow_inherit=True)
    if not mode:
        return await _chat_modes_overview(
            notice=f"{sym.STATE_FAILED} Unknown mode."
        )
    await chat_modes.ensure_loaded()
    clicked = int(chat_id or 0)
    configured = {item["chat_id"] for item in chat_modes.list_configured_chats()}
    # A callback may manage an existing configured chat, or the current chat
    # where it was clicked. Any other arbitrary chat id is refused.
    if target_chat != clicked and target_chat not in configured:
        return await _chat_modes_overview(
            notice=f"{sym.STATE_FAILED} That chat is not configured."
        )
    title = chat_modes.chat_title(target_chat)
    if target_chat == clicked:
        title = title or _chat_title_from_event(event)
    ok, detail = await chat_modes.set_chat_mode(target_chat, mode, title=title)
    notice = (
        f"{sym.OP_SAVE} {detail}" if ok else f"{sym.STATE_FAILED} {detail}"
    )
    await chat_modes.ensure_loaded()
    return await _chat_mode_view(target_chat, notice=notice)


def _parse_request_extra(extra: str, with_value: bool = False):
    raw = (extra or "").strip()
    if with_value:
        parts = raw.split(":", 1)
        if len(parts) != 2:
            return None, ""
        return parts[0], parts[1]
    return raw, ""


async def _ai_reply_view_action(event, extra: str, chat_id: int):
    request_id, view = _parse_request_extra(extra, with_value=True)
    if not request_id or view not in ("answer", "modes"):
        return None
    msg_id = _callback_message_id(event)
    if not msg_id:
        return None
    await chat_interaction.edit_reply_view(
        request_id, int(chat_id or 0), msg_id, view, event=event,
    )
    return None


async def _ai_reply_sources_action(event, extra: str, chat_id: int):
    request_id, page_raw = _parse_request_extra(extra, with_value=True)
    if not request_id:
        return None
    try:
        page = int(page_raw)
    except ValueError:
        page = 0
    msg_id = _callback_message_id(event)
    if not msg_id:
        return None
    await chat_interaction.edit_reply_view(
        request_id, int(chat_id or 0), msg_id, "sources", max(0, page),
        event=event,
    )
    return None


async def _ai_reply_set_mode_action(event, extra: str, chat_id: int):
    request_id, mode = _parse_request_extra(extra, with_value=True)
    if not request_id or not mode:
        return None
    msg_id = _callback_message_id(event)
    if not msg_id:
        return None
    await chat_interaction.set_reply_mode(
        request_id, int(chat_id or 0), msg_id, mode, event=event,
    )
    return None


async def _ai_reply_close_action(event, extra: str, chat_id: int):
    request_id, _rest = _parse_request_extra(extra, with_value=True)
    if not request_id:
        return None
    msg_id = _callback_message_id(event)
    await chat_interaction.close_reply_request(
        request_id, int(chat_id or 0), msg_id,
    )
    return None


async def _ai_reply_followup(
    event, extra: str, chat_id: int, kind: str,
) -> None:
    request_id = _parse_request_extra(extra)[0]
    if not request_id:
        return None
    ok, _detail, target_chat, target_message = await chat_interaction.request_followup(
        request_id, int(chat_id or 0), kind,
    )
    if not ok:
        return None
    from backend.helper import inline_engine
    client = inline_engine.get_self_client()
    if client is None:
        await chat_interaction.clear_followup(request_id)
        return None
    try:
        await client.send_message(
            target_chat,
            chat_interaction.followup_text(kind),
            reply_to=target_message,
        )
    except Exception as exc:  # noqa: BLE001 — honest failure, no duplicate claim
        logger.warning(
            "[AI_INTERACTION] follow-up send failed: %s", type(exc).__name__,
        )
        await chat_interaction.clear_followup(request_id)
    return None


async def _ai_reply_continue_action(event, extra: str, chat_id: int):
    return await _ai_reply_followup(
        event, extra, chat_id, chat_interaction.FOLLOWUP_CONTINUE,
    )


async def _ai_reply_wrong_action(event, extra: str, chat_id: int):
    return await _ai_reply_followup(
        event, extra, chat_id, chat_interaction.FOLLOWUP_WRONG,
    )


async def _ai_reply_inline_builder(event, extra: str) -> list:
    request_id = (extra or "").strip()
    if not request_id:
        return []
    result = await chat_interaction.build_working_inline_result(request_id)
    return [result] if result is not None else []


def register(client, owner_id: int) -> None:
    try:
        register_panel(
            "ai_chat_modes", _ai_chat_modes_panel_handler,
            parent="ai_settings", title="Interaction Modes",
        )
        register_inline_builder("ai_chat_modes", _ai_chat_modes_inline_builder)
        register_panel(
            "ai_chat_mode", _ai_chat_mode_panel_handler,
            parent="ai_chat_modes", title="Chat interaction mode",
        )
        register_inline_builder("ai_chat_mode", _ai_chat_mode_inline_builder)
        register_inline_builder("ai_reply", _ai_reply_inline_builder)
        register_action("ai_chat_modes_current", _ai_chat_modes_current_action)
        register_action("ai_chat_set_default", _ai_chat_set_default_action)
        register_action("ai_chat_set_mode", _ai_chat_set_mode_action)
        register_action("ai_reply_view", _ai_reply_view_action)
        register_action("ai_reply_sources", _ai_reply_sources_action)
        register_action("ai_reply_continue", _ai_reply_continue_action)
        register_action("ai_reply_wrong", _ai_reply_wrong_action)
        register_action("ai_reply_set_mode", _ai_reply_set_mode_action)
        register_action("ai_reply_close", _ai_reply_close_action)
        logger.info("AI chat interaction mode panels registered OK")
    except Exception as exc:
        logger.error("AI chat interaction mode registration FAILED: %s", exc)
