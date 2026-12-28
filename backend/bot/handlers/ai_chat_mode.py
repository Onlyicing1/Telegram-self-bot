"""Automatic AI interaction mode panels and response callbacks.

Two delivery modes exist: Default/Edit and Replace. The effective mode for a
chat is selected automatically from that chat's Telegram auto-delete timer:
an active timer uses Default/Edit, a disabled timer uses Replace, and an
unknown/detection failure safely falls back to Default/Edit.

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


def _callback_message_id(event: Any) -> int:
    value = getattr(event, "message_id", None)
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    query = getattr(event, "query", None)
    raw = getattr(query, "msg_id", None)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return 0


def _timer_client(event: Any) -> Any:
    # Timer detection always uses the owner's self client when available; a
    # Helper callback event's own client is the Helper Bot, not the owner.
    try:
        from backend.helper import inline_engine
        client = inline_engine.get_self_client()
    except Exception:
        client = None
    if client is None:
        client = getattr(event, "client", None) if event is not None else None
    return client


def _mode_description() -> str:
    return "\n".join([
        f"{sym.OP_EDIT} **Default/Edit** — standard edit-in-place delivery with the compact source list.",
        f"{sym.OP_CHAT} **Replace / Helper Panel** — replace the request with one Helper inline response and edit it in place.",
        "",
        "**Automatic selection**",
        "• Active auto-delete timer → Default/Edit",
        "• Disabled auto-delete timer → Replace",
        "• Unknown timer state → Default/Edit (safe fallback)",
        "Any active duration counts; there is no timer threshold.",
    ])


async def _resolve_chat(chat_id: int, event: Any = None) -> dict[str, Any]:
    try:
        return await chat_modes.resolve_mode(
            chat_id,
            client=_timer_client(event),
            peer=getattr(event, "input_chat", None) if event is not None else None,
        )
    except Exception as exc:  # noqa: BLE001 — detection never breaks a panel
        logger.warning("chat mode panel resolve failed: %s", type(exc).__name__)
        return chat_modes.resolve_cached(chat_id)


async def _chat_modes_overview(
    chat_id: Any = None, event: Any = None, notice: str = "",
) -> tuple[str, str, list]:
    lines = ["**Interaction Modes**", ""]
    if notice:
        lines.insert(0, f"{notice}\n")
    if _valid_chat_id(chat_id):
        info = await _resolve_chat(int(chat_id), event)
        lines.extend([
            f"Current chat: `{int(chat_id)}`",
            f"Auto-delete timer · {chat_modes.timer_state_label(info.get('timer_state'), info.get('timer_period'))}",
            f"Effective · {chat_modes.mode_label(info['mode'], long=True)}",
            "",
        ])
    lines.append(_mode_description())
    builder = InlinePanelBuilder()
    if _valid_chat_id(chat_id):
        builder.add_row(
            sym.label(sym.OP_CHAT, "This chat's mode…"),
            "action:ai_chat_modes_current",
        )
    _nav_buttons(builder)
    return "Interaction Modes", "\n".join(lines), builder.build()


async def _chat_mode_view(
    chat_id: int, event: Any = None, notice: str = "", *, from_settings: bool = False,
) -> tuple[str, str, list]:
    info = await _resolve_chat(chat_id, event)
    lines = [
        "**Chat interaction mode**",
        "",
        f"Chat: `{chat_id}`",
        f"Auto-delete timer: {chat_modes.timer_state_label(info.get('timer_state'), info.get('timer_period'))}",
        f"Effective: {chat_modes.mode_label(info['mode'], long=True)}",
        "",
        "_Automatic rule: an active auto-delete timer uses Default/Edit; a disabled timer uses Replace; an unknown timer falls back to Default/Edit._",
        "_Changes apply to later requests only. An active request keeps its snapshot._",
    ]
    if notice:
        lines.insert(0, f"{notice}\n")
    builder = InlinePanelBuilder()
    if from_settings:
        builder.add_row(
            sym.label(sym.OP_BACK, "Back to AI settings"),
            "panel:ai_settings",
        )
    else:
        builder.add_row(
            sym.label(sym.OP_BACK, "Back to interaction modes"),
            "panel:ai_chat_modes",
        )
        _nav_buttons(builder)
    return "Chat interaction mode", "\n".join(lines), builder.build()


async def _ai_chat_modes_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    chat_id = getattr(event, "chat_id", None) if event is not None else None
    return await _chat_modes_overview(chat_id=chat_id, event=event)


async def _ai_chat_modes_inline_builder(event, extra: str) -> list:
    result = await _ai_chat_modes_panel_handler(event, extra)
    if result is None:
        return [render("Interaction Modes", "Error.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


async def _ai_replace_inline_builder(event, extra: str) -> list:
    """Render one Replace request through the working Helper inline flow."""
    from backend.helper.inline_engine import make_result

    record = await chat_interaction.get_request(extra)
    if record is None:
        return [make_result("This response is no longer available.", "", buttons=[])]
    text, rows = chat_interaction.replace_panel_view(record)
    return [make_result(text, "", buttons=rows)]


async def _ai_chat_modes_current_action(event, extra: str, chat_id: int):
    if not _valid_chat_id(chat_id):
        return "Chat interaction mode", f"{sym.STATE_FAILED} Unknown chat.", []
    return await _chat_mode_view(int(chat_id), event=event, from_settings=True)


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


def _request_id_only(extra: str) -> str:
    return (extra or "").split(":", 1)[0].strip()


async def _ai_reply_close_action(event, extra: str, chat_id: int):
    request_id = _request_id_only(extra)
    if not request_id:
        return None
    msg_id = _callback_message_id(event)
    if not msg_id:
        return None
    await chat_interaction.close_reply_request(
        request_id, int(chat_id or 0), msg_id, event=event,
    )
    return None


async def _ai_reply_continue_action(event, extra: str, chat_id: int):
    request_id = _request_id_only(extra)
    if not request_id:
        return None
    msg_id = _callback_message_id(event)
    if not msg_id:
        return None
    from backend.bot.handlers import ai_unified
    engine = ai_unified._get_engine()
    await chat_interaction.continue_reply_search(
        request_id, int(chat_id or 0), msg_id,
        event=event, engine=engine, background=True,
    )
    return None


async def _ai_reply_wrong_action(event, extra: str, chat_id: int):
    request_id = _request_id_only(extra)
    if not request_id:
        return None
    msg_id = _callback_message_id(event)
    if not msg_id:
        return None
    from backend.bot.handlers import ai_unified
    engine = ai_unified._get_engine()
    await chat_interaction.mark_reply_wrong(
        request_id, int(chat_id or 0), msg_id,
        event=event, engine=engine, background=True,
    )
    return None


def register(client, owner_id: int) -> None:
    try:
        register_panel(
            "ai_chat_modes", _ai_chat_modes_panel_handler,
            parent="ai_settings", title="Interaction Modes",
        )
        register_inline_builder("ai_chat_modes", _ai_chat_modes_inline_builder)
        register_inline_builder("ai_replace", _ai_replace_inline_builder)
        register_action("ai_chat_modes_current", _ai_chat_modes_current_action)
        register_action("ai_reply_view", _ai_reply_view_action)
        register_action("ai_reply_sources", _ai_reply_sources_action)
        register_action("ai_reply_close", _ai_reply_close_action)
        register_action("ai_reply_continue", _ai_reply_continue_action)
        register_action("ai_reply_wrong", _ai_reply_wrong_action)
        logger.info("AI chat interaction mode panels registered OK")
    except Exception as exc:
        logger.error("AI chat interaction mode registration FAILED: %s", exc)
