"""
Menu     — Mother Panel — the central navigation root of LifeOS.
Falls back to plain-text edit-in-place when the helper bot is not available.

The textual command is the literal word ``Menu`` (raw outgoing text — the
decorative Glass UI font never applies to command matching).
"""
import logging
import os
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telethon import events

from backend import health
from backend import diagnostics as _diag_runtime
from backend.bot.handlers.guard import is_owner
from backend.helper import (
    InlinePanelBuilder,
    register_panel,
    register_inline_builder,
    register_action,
    register_input,
    send_inline_panel,
    render,
    render_edit,
    get_target,
    toggle_auto_close,
)
from backend.helper.client import get_client
from backend.helper.rpc_timeout import rpc_await
from backend.helper.styles import PRIMARY
from backend.helper import symbols as sym
from backend.telegram_api.peers import PeerType, classify_entity

_RPC_T = 30.0

#: Display labels for the normalized peer vocabulary (General → Chat & IDs).
_PEER_TYPE_LABELS = {
    PeerType.PRIVATE_USER: "Private",
    PeerType.PRIVATE_BOT: "Bot",
    PeerType.BASIC_GROUP: "Group",
    PeerType.SUPERGROUP: "Supergroup",
    PeerType.BROADCAST_CHANNEL: "Channel",
}


def _resolve_tz() -> str:
    try:
        tz_str = os.getenv("TZ", "Asia/Tehran")
        ZoneInfo(tz_str)
        return tz_str
    except (ZoneInfoNotFoundError, Exception):
        return "UTC"


logger = logging.getLogger(__name__)


def _build_general_buttons() -> list:
    from backend.services import settings_service

    builder = InlinePanelBuilder()
    builder.add_row("Ping", "action:general_ping", PRIMARY)
    builder.add_row("Chat & Msg IDs", "action:general_id", PRIMARY)
    builder.add_row("Health Dashboard", "action:general_health", PRIMARY)
    # Label reflects the ACTUAL stored setting (never a hardcoded/stale value);
    # the setting is read through the existing settings_service cache.
    auto = settings_service.is_auto_reaction_enabled()
    builder.add_row(
        f"Auto-Reaction: {sym.label(sym.OP_SAVE, 'ON') if auto else sym.label(sym.OP_CLOSE, 'OFF')}",
        "action:general_toggle_auto_reaction",
        PRIMARY,
    )
    intel = settings_service.is_intelligent_reaction_enabled()
    builder.add_row(
        f"Intelligent Reaction: {sym.label(sym.OP_SAVE, 'ON') if intel else sym.label(sym.OP_CLOSE, 'OFF')}",
        "action:general_toggle_intelligent_reaction",
        PRIMARY,
    )
    builder.add_row("Set Reaction Probability", "input:general:intelligent_reaction_probability", PRIMARY)
    builder.add_row("Select Reaction", f"panel:{_REACTION_PANEL}", PRIMARY)
    return builder.build()


async def _general_body() -> str:
    from backend.services import settings_service

    auto = settings_service.is_auto_reaction_enabled()
    intel = settings_service.is_intelligent_reaction_enabled()
    probability = settings_service.intelligent_reaction_probability()
    emoji = settings_service.auto_reaction_emoji()
    selected = emoji if emoji else "— none —"
    return (
        "**General**\n\n"
        "Tap a button to execute instantly.\n\n"
        f"Auto-Reaction: {sym.label(sym.OP_SAVE, 'ON') if auto else sym.label(sym.OP_CLOSE, 'OFF')}\n"
        f"Selected reaction: {selected}\n"
        f"Intelligent Reaction: {sym.label(sym.OP_SAVE, 'ON') if intel else sym.label(sym.OP_CLOSE, 'OFF')}\n"
        f"Reaction Probability: {probability}%\n\n"
        "_The two reaction modes are mutually exclusive: turning one ON turns the other OFF._\n\n"
        "_Probability is the owner's fixed setting; the AI never changes it. "
        "0% never reacts, 100% always reacts._"
    )


# ── Auto-Reaction selector (Emoji Stage 2) ────────────────────────────────
#: The reaction picker is a sub-panel of General, so the shared renderer
#: injects the standard Back/Home/Close navigation row for it.
_REACTION_PANEL = "general_reactions"
_REACTION_PAGE_SIZE = 10


def _reaction_page_of(extra: str) -> int:
    page_s = str(extra or "").lstrip(":")
    try:
        return max(0, int(page_s or 0))
    except (TypeError, ValueError):
        return 0


async def _render_reaction_picker(
    page: int, *, notice: str | None = None, force: bool = False,
) -> tuple[str, str, list]:
    """Render the Auto-Reaction selector from Telegram's own catalog.

    The catalog is read cache-first (a fresh cache serves without a request;
    a stale/empty cache re-reads Telegram) unless ``force`` is set (the
    explicit Refresh action). Every option is a real Telegram reaction; the
    selection is persisted as the EXACT emoji value Telegram exposed, and
    the option INDEX (never the raw emoji) travels in the callback data so
    the payload stays within Telegram's bound while the underlying value is
    resolved server-side from the same catalog.
    """
    from backend.services import reaction_source_service, settings_service
    from backend.helper.inline_engine import get_self_client

    result = await reaction_source_service.load_reactions(get_self_client(), force=force)
    options = result.get("options") or []
    current = settings_service.auto_reaction_emoji()
    auto = settings_service.is_auto_reaction_enabled()

    page_count = max(1, (len(options) + _REACTION_PAGE_SIZE - 1) // _REACTION_PAGE_SIZE)
    page = max(0, min(page, page_count - 1))
    start = page * _REACTION_PAGE_SIZE
    window = options[start:start + _REACTION_PAGE_SIZE]

    lines = [
        "**Auto-Reaction**",
        "",
        f"Toggle: {sym.label(sym.OP_SAVE, 'ON') if auto else sym.label(sym.OP_CLOSE, 'OFF')}",
        f"Selected: {current if current else '— none —'}",
    ]
    if notice:
        lines.extend(["", notice])
    if not result.get("ok"):
        lines.extend(["", f"{sym.STATE_WARNING} {result.get('detail') or 'Reactions unavailable.'}"])
    elif not options:
        lines.extend(["", "_Telegram returned no usable reactions for this account._"])
    else:
        lines.extend(["", f"_{len(options)} reaction(s) available · page {page + 1}/{page_count}_"])

    builder = InlinePanelBuilder()
    for offset in range(0, len(window), 2):
        pair = []
        for j in (offset, offset + 1):
            if j >= len(window):
                break
            option = window[j]
            idx = start + j
            mark = f"{sym.OP_SAVE} " if option.get("emoji") == current else ""
            pair.append((
                f"{mark}{reaction_source_service.option_label(option)}",
                f"action:general_reaction_set:{idx}",
            ))
        builder.add_buttons(*pair)
    if page_count > 1:
        builder.add_buttons(
            (sym.OP_PREV, f"panel:{_REACTION_PANEL}:{max(0, page - 1)}"),
            (f"{sym.PAGE_CURRENT} {page + 1}/{page_count}", f"panel:{_REACTION_PANEL}:{page}"),
            (sym.OP_NEXT, f"panel:{_REACTION_PANEL}:{min(page_count - 1, page + 1)}"),
        )
    builder.add_row(sym.label(sym.OP_REFRESH, "Refresh"), "action:general_reaction_refresh")
    builder.add_row(sym.label(sym.OP_BACK, "Back"), "panel:general")
    return "Auto-Reaction", "\n".join(lines), builder.build()


async def _reaction_picker_handler(event, extra: str) -> tuple[str, str, list] | None:
    return await _render_reaction_picker(_reaction_page_of(extra))


async def _general_reaction_refresh_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """Explicit Refresh: re-read the catalog from Telegram, bypassing cache."""
    return await _render_reaction_picker(0, notice=f"{sym.OP_REFRESH} Refreshed from Telegram.", force=True)


async def _general_reaction_set_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """Persist the reaction at the given INDEX of the cached catalog.

    The index is resolved against the SAME catalog the picker rendered, and
    the persisted value is the exact emoji Telegram exposed — never the
    callback payload and never a substituted glyph. An out-of-range index or
    a missing catalog fails closed without changing the setting.
    """
    from backend.services import reaction_source_service, settings_service

    try:
        idx = int(str(extra).lstrip(":"))
    except (TypeError, ValueError):
        idx = -1
    options = reaction_source_service.cached_options()
    if not options or idx < 0 or idx >= len(options):
        return await _render_reaction_picker(
            0, notice="Selection out of date — the list changed. Try again.",
        )
    emoji = options[idx].get("emoji")
    if not settings_service.set_auto_reaction_emoji(emoji):
        return await _render_reaction_picker(
            0, notice=f"{sym.STATE_FAILED} Could not save the selection — storage failed.",
        )
    return await _render_reaction_picker(
        idx // _REACTION_PAGE_SIZE, notice=f"{sym.OP_SAVE} Reaction set to {emoji}.",
    )


def _build_menu_buttons() -> list:
    builder = InlinePanelBuilder()
    builder.add_buttons(
        ("Save", "panel:save", PRIMARY),
        ("Delete", "panel:del", PRIMARY),
    )
    builder.add_buttons(
        ("Profile", "panel:profile", PRIMARY),
        ("Database", "panel:db", PRIMARY),
    )
    builder.add_buttons(
        ("General", "panel:general", PRIMARY),
        ("Settings", "panel:settings", PRIMARY),
        ("Cipher", "panel:cipher", PRIMARY),
    )
    builder.add_row("Todo", "panel:todo", PRIMARY)
    builder.add_row("AI", "panel:ai", PRIMARY)
    builder.add_row("History & Intelligence", "panel:history", PRIMARY)
    # ONE new top-level category: appearance personalization lives under its
    # own panel, never as individual controls on the main menu.
    builder.add_row("Appearance", "panel:appearance", PRIMARY)
    return builder.build()


async def _menu_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    return "LifeOS", "Choose a category:", _build_menu_buttons()


async def _menu_inline_builder(event, extra: str) -> list:
    return [render("LifeOS", "Choose a category:", _build_menu_buttons())]


async def _general_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    return "General", await _general_body(), _build_general_buttons()


async def _general_inline_builder(event, extra: str) -> list:
    return [render("General", await _general_body(), _build_general_buttons())]


async def _profile_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    builder = InlinePanelBuilder()
    builder.add_row("Bio", "panel:bio", PRIMARY)
    builder.add_row("Username", "panel:username", PRIMARY)
    return "Profile", "Choose a section:", builder.build()


async def _profile_inline_builder(event, extra: str) -> list:
    builder = InlinePanelBuilder()
    builder.add_row("Bio", "panel:bio", PRIMARY)
    builder.add_row("Username", "panel:username", PRIMARY)
    return [render("Profile", "Choose a section:", builder.build())]


def _build_cipher_buttons() -> list:
    builder = InlinePanelBuilder()
    builder.add_row("Private Messages", "panel:pm", PRIMARY)
    builder.add_row("Ghost Seen", "panel:ghost_seen_v2", PRIMARY)
    builder.add_row("Anti-Edit / Anti-Delete", "panel:archive", PRIMARY)
    return builder.build()


async def _cipher_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    return "Cipher", "Private Communications\n\nChoose a section:", _build_cipher_buttons()


async def _cipher_inline_builder(event, extra: str) -> list:
    return [
        render(
            "Cipher",
            "Private Communications\n\nChoose a section:",
            _build_cipher_buttons(),
        )
    ]


async def _build_settings_body() -> str:
    from backend.services import settings_service
    ac = settings_service.is_auto_close_enabled()
    acd = settings_service.auto_close_delay()
    mds = settings_service.max_deep_save_mb()
    dbs = settings_service.delete_batch_size()
    lrd = settings_service.log_retention_days()
    pts = settings_service.panel_timeout_seconds()
    amp = settings_service.is_allow_multiple_panels()
    rep = settings_service.is_reuse_existing_panel()
    lang = settings_service.language()
    dbg = settings_service.is_debug_callbacks()
    oo = settings_service.is_owner_only()

    def _state(on: bool) -> str:
        return "ON" if on else "OFF"

    lines = [
        f"**Auto-close:** {_state(ac)} ({acd}s)",
        f"**Max deep save:** {mds} MB",
        f"**Delete batch:** {dbs}",
        f"**Log retention:** {lrd} days",
        f"**Panel timeout:** {pts}s",
        f"**Multiple panels:** {_state(amp)}",
        f"**Reuse panel:** {_state(rep)}",
        f"**Language:** {lang}",
        f"**Debug callbacks:** {_state(dbg)}",
        f"**Owner only:** {_state(oo)}",
    ]
    return "\n".join(lines)


_FONT_PAGE_SIZE = 8
_font_page: int = 0


def _font_panel_page(current_key: str) -> tuple[str, str, list]:
    from backend.helper.font_style import FONT_KEYS, _FONT_BY_KEY, font_option_label

    pages = [FONT_KEYS[i:i + _FONT_PAGE_SIZE] for i in range(0, len(FONT_KEYS), _FONT_PAGE_SIZE)]
    page = min(max(_font_page, 0), len(pages) - 1) if pages else 0
    builder = InlinePanelBuilder()
    for key in pages[page] if pages else ():
        mark = sym.STATE_COMPLETED if key == current_key else sym.SEPARATOR
        # Each option demonstrates itself in its own style.
        builder.add_row(f"{mark} {font_option_label(key)}", f"action:font_set:{key}")
    if len(pages) > 1:
        builder.add_buttons(
            (sym.label(sym.OP_PREV, "Prev"), "action:font_page:prev"),
            (f"{sym.PAGE_CURRENT} {page + 1}/{len(pages)}", "panel:_nav:noop"),
            (f"Next {sym.OP_NEXT}", "action:font_page:next"),
        )
    label = _FONT_BY_KEY[current_key].label
    body = (
        f"Current: **{label}**\n"
        "Applies to all Glass UI panels and buttons.\n\n"
        "English/Latin text is styled; Persian renders normally; "
        "IDs, code spans and URLs are never restyled."
    )
    return "Font", body, builder.build()


async def _font_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    from backend.helper.font_style import normalize_font_key
    from backend.services import settings_service
    return _font_panel_page(normalize_font_key(settings_service.dashboard_font()))


async def _font_set_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    from backend.helper.font_style import is_valid_font, normalize_font_key
    from backend.services import settings_service

    key = extra.strip()
    if not is_valid_font(key):
        return "Font", "Invalid selection — keeping the previous font.", []
    settings_service.set_dashboard_font(key)
    return _font_panel_page(key)


async def _font_page_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    global _font_page
    from backend.helper.font_style import FONT_KEYS, normalize_font_key
    from backend.services import settings_service

    total = max(1, (len(FONT_KEYS) + _FONT_PAGE_SIZE - 1) // _FONT_PAGE_SIZE)
    if extra == "prev":
        _font_page = max(0, _font_page - 1)
    elif extra == "next":
        _font_page = min(total - 1, _font_page + 1)
    return _font_panel_page(normalize_font_key(settings_service.dashboard_font()))


async def _settings_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    builder = InlinePanelBuilder()
    builder.add_row("Toggle Auto-close", "action:settings_toggle_autoclose", PRIMARY)
    builder.add_row("Toggle Debug Callbacks", "action:settings_toggle_debug_callbacks", PRIMARY)
    builder.add_row("Toggle Owner Only", "action:settings_toggle_owner_only", PRIMARY)
    builder.add_row("Toggle Multiple Panels", "action:settings_toggle_multiple_panels", PRIMARY)
    builder.add_row("Toggle Reuse Panel", "action:settings_toggle_reuse_panel", PRIMARY)
    builder.add_row("Set Auto-close Delay", "input:settings:auto_close_delay", PRIMARY)
    builder.add_row("Set Max Deep Save", "input:settings:max_deep_save_mb", PRIMARY)
    builder.add_row("Set Delete Batch Size", "input:settings:delete_batch_size", PRIMARY)
    builder.add_row("Set Log Retention", "input:settings:log_retention_days", PRIMARY)
    builder.add_row("Set Panel Timeout", "input:settings:panel_timeout_seconds", PRIMARY)
    builder.add_row("Bandwidth Usage", f"panel:{_BANDWIDTH_PANEL}", PRIMARY)
    builder.add_row("Font", "panel:font", PRIMARY)
    return "Settings", await _build_settings_body(), builder.build()


async def _settings_inline_builder(event, extra: str) -> list:
    return [render("Settings", await _build_settings_body(), [])]


async def _settings_toggle_autoclose_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    new_val = toggle_auto_close()
    return "Settings", f"Auto-close is now {'ON' if new_val else 'OFF'}", []


async def _settings_toggle_debug_callbacks_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    from backend.services import settings_service
    new_val = settings_service.toggle_debug_callbacks()
    return "Settings", f"Debug callbacks is now {'ON' if new_val else 'OFF'}", []


async def _settings_toggle_owner_only_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    from backend.services import settings_service
    new_val = settings_service.toggle_owner_only()
    return "Settings", f"Owner only is now {'ON' if new_val else 'OFF'}", []


async def _settings_toggle_multiple_panels_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    from backend.services import settings_service
    new_val = settings_service.toggle_allow_multiple_panels()
    return "Settings", f"Multiple panels is now {'ON' if new_val else 'OFF'}", []


async def _settings_toggle_reuse_panel_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    from backend.services import settings_service
    new_val = settings_service.toggle_reuse_existing_panel()
    return "Settings", f"Reuse panel is now {'ON' if new_val else 'OFF'}", []


async def _settings_auto_close_delay_handler(text, chat_id, msg_id, inline_chat_id, inline_msg_id):
    from backend.services import settings_service
    from backend.helper.inline_engine import _self_client
    text = text.strip()
    if not text.isdigit():
        result = "Please enter a number between 5 and 3600."
    else:
        ok = settings_service.set_auto_close_delay(int(text))
        result = f"Auto-close delay set to {text}s" if ok else "Value must be between 5 and 3600."
    helper = get_client()
    if helper and inline_chat_id and inline_msg_id:
        try:
            await helper.edit_message(inline_chat_id, inline_msg_id, result)
        except Exception as exc:
            logger.warning("settings auto_close_delay inline edit failed: %s", exc)
    if _self_client:
        try:
            await _self_client.delete_messages(chat_id, [msg_id])
        except Exception:
            pass


async def _settings_max_deep_save_mb_handler(text, chat_id, msg_id, inline_chat_id, inline_msg_id):
    from backend.services import settings_service
    from backend.helper.inline_engine import _self_client
    text = text.strip()
    if not text.isdigit():
        result = "Please enter a number between 1 and 500."
    else:
        ok = settings_service.set_max_deep_save_mb(int(text))
        result = f"Max deep save set to {text} MB" if ok else "Value must be between 1 and 500."
    helper = get_client()
    if helper and inline_chat_id and inline_msg_id:
        try:
            await helper.edit_message(inline_chat_id, inline_msg_id, result)
        except Exception as exc:
            logger.warning("settings max_deep_save_mb inline edit failed: %s", exc)
    if _self_client:
        try:
            await _self_client.delete_messages(chat_id, [msg_id])
        except Exception:
            pass


async def _settings_delete_batch_size_handler(text, chat_id, msg_id, inline_chat_id, inline_msg_id):
    from backend.services import settings_service
    from backend.helper.inline_engine import _self_client
    text = text.strip()
    if not text.isdigit():
        result = "Please enter a number between 1 and 100."
    else:
        ok = settings_service.set_delete_batch_size(int(text))
        result = f"Delete batch size set to {text}" if ok else "Value must be between 1 and 100."
    helper = get_client()
    if helper and inline_chat_id and inline_msg_id:
        try:
            await helper.edit_message(inline_chat_id, inline_msg_id, result)
        except Exception as exc:
            logger.warning("settings delete_batch_size inline edit failed: %s", exc)
    if _self_client:
        try:
            await _self_client.delete_messages(chat_id, [msg_id])
        except Exception:
            pass


async def _settings_log_retention_handler(text, chat_id, msg_id, inline_chat_id, inline_msg_id):
    from backend.services import settings_service
    from backend.helper.inline_engine import _self_client
    text = text.strip()
    if not text.isdigit():
        result = "Please enter a number between 1 and 365."
    else:
        ok = settings_service.set_log_retention_days(int(text))
        result = f"Log retention set to {text} days" if ok else "Value must be between 1 and 365."
    helper = get_client()
    if helper and inline_chat_id and inline_msg_id:
        try:
            await helper.edit_message(inline_chat_id, inline_msg_id, result)
        except Exception as exc:
            logger.warning("settings log_retention inline edit failed: %s", exc)
    if _self_client:
        try:
            await _self_client.delete_messages(chat_id, [msg_id])
        except Exception:
            pass


async def _settings_panel_timeout_handler(text, chat_id, msg_id, inline_chat_id, inline_msg_id):
    from backend.services import settings_service
    from backend.helper.inline_engine import _self_client
    text = text.strip()
    if not text.isdigit():
        result = "Please enter a number between 30 and 3600."
    else:
        ok = settings_service.set_panel_timeout_seconds(int(text))
        result = f"Panel timeout set to {text}s" if ok else "Value must be between 30 and 3600."
    helper = get_client()
    if helper and inline_chat_id and inline_msg_id:
        try:
            await helper.edit_message(inline_chat_id, inline_msg_id, result)
        except Exception as exc:
            logger.warning("settings panel_timeout inline edit failed: %s", exc)
    if _self_client:
        try:
            await _self_client.delete_messages(chat_id, [msg_id])
        except Exception:
            pass


async def _settings_language_handler(text, chat_id, msg_id, inline_chat_id, inline_msg_id):
    from backend.services import settings_service
    from backend.helper.inline_engine import _self_client
    text = text.strip()
    if not text:
        result = "Language cannot be empty."
    else:
        ok = settings_service.set_language(text)
        result = f"Language set to {text}" if ok else "Invalid language."
    helper = get_client()
    if helper and inline_chat_id and inline_msg_id:
        try:
            await helper.edit_message(inline_chat_id, inline_msg_id, result)
        except Exception as exc:
            logger.warning("settings language inline edit failed: %s", exc)
    if _self_client:
        try:
            await _self_client.delete_messages(chat_id, [msg_id])
        except Exception:
            pass


# ── Outbound bandwidth usage (read-only governor view) ────────────────────
#: Child panel of Settings. It reads ONLY through the governor's
#: ``get_outbound_usage()``; the handler never queries Supabase directly.
_BANDWIDTH_PANEL = "bandwidth"
_BANDWIDTH_UTC_NOTE = (
    "Accounting periods use UTC — the daily period resets at 00:00 UTC and "
    "the monthly period at 00:00 UTC on the 1st."
)

_BANDWIDTH_STATE_LABELS = {
    "normal": "Normal",
    "near_limit": "Near limit",
    "exhausted": "Exhausted",
}


def _format_bandwidth_bytes(value) -> str:
    """Render a byte count in decimal MB/GB with useful precision."""
    try:
        count = max(0, int(value))
    except (TypeError, ValueError):
        return "—"
    if count >= 1_000_000_000:
        return f"{count / 1_000_000_000:.3f} GB"
    if count >= 1_000_000:
        return f"{count / 1_000_000:.3f} MB"
    if count >= 1_000:
        return f"{count / 1_000:.1f} KB"
    return f"{count} B"


def _bandwidth_unavailable_body(detail: str) -> str:
    return "\n".join([
        f"{sym.STATE_WARNING} **Usage unavailable**",
        "",
        detail or "The stored accounting state could not be read.",
        "",
        "No usage figures are shown because an unreadable state cannot be "
        "distinguished from a real zero by showing numbers.",
        "",
        _BANDWIDTH_UTC_NOTE,
    ])


def _bandwidth_body(usage: dict) -> str:
    state = str(usage.get("state") or "normal")
    label = _BANDWIDTH_STATE_LABELS.get(state, state)
    return "\n".join([
        f"**Today (UTC)** · {usage.get('daily_period') or '—'}",
        f"Used: {_format_bandwidth_bytes(usage.get('daily_used_bytes'))} "
        f"of {_format_bandwidth_bytes(usage.get('daily_limit_bytes'))}",
        f"Remaining: {_format_bandwidth_bytes(usage.get('daily_remaining_bytes'))}",
        "",
        f"**This month (UTC)** · {usage.get('monthly_period') or '—'}",
        f"Used: {_format_bandwidth_bytes(usage.get('monthly_used_bytes'))} "
        f"of {_format_bandwidth_bytes(usage.get('monthly_limit_bytes'))}",
        f"Remaining: {_format_bandwidth_bytes(usage.get('monthly_remaining_bytes'))}",
        "",
        f"**State:** {label}",
        "",
        _BANDWIDTH_UTC_NOTE,
    ])


def _egress_emergency_body(status: dict) -> str:
    """Bounded, content-free emergency containment status for this panel."""
    if status.get("valid") is False:
        return "\n".join([
            f"{sym.STATE_WARNING} **Misconfigured — governed transfers are refused**",
            str(status.get("error") or "The containment configuration could not be read."),
        ])
    limits = status.get("limits") or {}
    process = status.get("process") or {}
    usage = status.get("usage") or {}
    max_transfer = limits.get("max_transfer_bytes")
    daily_cap = limits.get("daily_cap_bytes")
    max_concurrent = int(limits.get("max_concurrent") or 0)
    active = int(process.get("active") or 0)
    inflight = int(process.get("inflight_bytes") or 0)
    mode = "ON" if status.get("enabled") else "OFF"
    concurrent = (
        f"**Concurrent transfers:** {active} active of {max_concurrent} "
        f"(peak {int(process.get('peak_active') or 0)})"
    )
    if inflight:
        concurrent += f" · in-flight {_format_bandwidth_bytes(inflight)}"
    lines = [
        f"**Mode:** {mode} · a change requires a restart/redeploy",
        "**Single-transfer limit:** " + (
            f"{_format_transfer_mib(max_transfer)}"
            if max_transfer else "existing per-path limit only"
        ),
        concurrent,
        "**Accounting:** " + (
            "trusted" if usage.get("available") else "unavailable"
        ),
    ]
    if daily_cap:  # a configured cap is always evaluated from the same ledger
        used = int(usage.get("daily_used_bytes") or 0)
        remaining = usage.get("daily_remaining_bytes")
        lines.append(
            "**Daily governed cap:** "
            f"used {_format_bandwidth_bytes(used)} of {_format_bandwidth_bytes(daily_cap)}"
            + (f" · remaining {_format_bandwidth_bytes(remaining)}"
               if remaining is not None else "")
        )
    allowed = status.get("transfers_allowed") is True
    large_allowed = status.get("large_transfers_allowed") is True
    if not allowed:
        line = f"refused ({status.get('refusal_reason') or 'unavailable'})"
    elif not large_allowed:
        large_min = limits.get("large_transfer_min_bytes")
        line = (
            f"allowed below {_format_transfer_mib(large_min)} · "
            "large transfers refused (large upload already in flight)"
        )
    else:
        line = "allowed"
    lines.append("**New governed transfers:** " + line)
    lines.append(
        "**Since restart:** "
        f"{int(process.get('admitted') or 0)} admitted · "
        f"{int(process.get('refused') or 0)} refused"
        + (f" · last {process.get('last_refusal')}" if process.get("last_refusal") else "")
    )
    return "\n".join(lines)


def _format_transfer_mib(value) -> str:
    try:
        count = max(0, int(value))
    except (TypeError, ValueError):
        return "—"
    return f"{count / (1024 * 1024):.1f} MiB"


def _render_platform_bandwidth_body(usage: dict) -> str:
    if usage.get("available") is not True:
        return "\n".join([
            "**Render platform outbound bandwidth**",
            "**Status:** Unavailable",
            str(usage.get("detail") or "Render did not return a verifiable metric."),
            "No Render usage figure is inferred when the API response is unavailable.",
        ])
    monthly_label = str(usage.get("monthly_period") or "—")
    if usage.get("monthly_is_partial") is True:
        coverage_start = str(usage.get("monthly_coverage_start") or "").split("T", 1)[0]
        monthly_label = f"{monthly_label} · partial from {coverage_start or '—'}"
    return "\n".join([
        "**Render platform outbound bandwidth**",
        f"**Today (UTC)** · {usage.get('daily_period') or '—'}",
        f"Used: {_format_bandwidth_bytes(usage.get('daily_used_bytes'))}",
        "",
        f"**This month (UTC)** · {monthly_label}",
        f"Used: {_format_bandwidth_bytes(usage.get('monthly_used_bytes'))}",
        "",
        f"Latest reported point: {usage.get('latest_data_at') or '—'}",
        f"Reported hourly data points: {int(usage.get('data_points') or 0)}",
        "_Render publishes hourly bandwidth points; new points may appear about 60 minutes after their measurement window ends._",
    ])


async def _bandwidth_render(*, notice: str = "") -> tuple[str, str, list]:
    from backend.services import (
        egress_emergency,
        outbound_bandwidth_service,
        render_bandwidth_service,
    )

    try:
        usage = await outbound_bandwidth_service.get_outbound_usage()
    except Exception as exc:  # noqa: BLE001 — never fabricate a reading
        usage = {
            "available": False,
            "detail": f"accounting read failed ({type(exc).__name__})",
        }

    try:
        render_usage = await render_bandwidth_service.get_render_bandwidth_usage()
    except Exception as exc:  # noqa: BLE001 — keep the two sources independent
        render_usage = {
            "available": False,
            "detail": f"Render metrics request failed ({type(exc).__name__})",
        }

    try:
        containment = await egress_emergency.get_status(usage=usage)
    except Exception as exc:  # noqa: BLE001 — the panel never fabricates a state
        containment = {
            "valid": False,
            "error": f"containment status read failed ({type(exc).__name__})",
        }

    if usage.get("available", True) is False:
        governor_body = _bandwidth_unavailable_body(str(usage.get("detail") or ""))
    else:
        governor_body = _bandwidth_body(usage)

    body = "\n\n".join([
        "**LifeOS upload governor — tracked payload reservations**",
        governor_body,
        "**Emergency egress containment**",
        _egress_emergency_body(containment),
        "**Render platform — actual outbound bandwidth metric**",
        _render_platform_bandwidth_body(render_usage),
        "_These are different measurements: the governor tracks only guarded application payloads; Render measures service egress._",
    ])
    if notice:
        body = f"{body}\n\n{notice}"

    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_REFRESH, "Refresh"), "action:bandwidth_refresh", PRIMARY)
    return "Bandwidth Usage", body, builder.build()


async def _bandwidth_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    return await _bandwidth_render()


async def _bandwidth_refresh_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """Re-read usage and repaint the SAME panel message (never a second one)."""
    return await _bandwidth_render(notice=f"{sym.OP_REFRESH} Refreshed both usage sources.")


def _register_panels() -> None:
    register_panel("settings", _settings_panel_handler, parent="menu", title="Settings")
    register_inline_builder("settings", _settings_inline_builder)
    register_panel(
        _BANDWIDTH_PANEL, _bandwidth_panel_handler, parent="settings",
        title="Bandwidth Usage",
    )
    register_action("bandwidth_refresh", _bandwidth_refresh_action)
    register_panel("general", _general_panel_handler, parent="menu", title="General")
    register_inline_builder("general", _general_inline_builder)
    register_panel(
        _REACTION_PANEL, _reaction_picker_handler, parent="general", title="Auto-Reaction",
    )
    register_action("general_reaction_refresh", _general_reaction_refresh_action)
    register_action("general_reaction_set", _general_reaction_set_action)
    register_panel("font", _font_panel_handler, parent="settings", title="Font")
    register_action("font_set", _font_set_action)
    register_action("font_page", _font_page_action)
    register_action("settings_toggle_autoclose", _settings_toggle_autoclose_action)
    register_action("settings_toggle_debug_callbacks", _settings_toggle_debug_callbacks_action)
    register_action("settings_toggle_owner_only", _settings_toggle_owner_only_action)
    register_action("settings_toggle_multiple_panels", _settings_toggle_multiple_panels_action)
    register_action("settings_toggle_reuse_panel", _settings_toggle_reuse_panel_action)
    register_action("general_ping", _general_ping_action)
    register_action("general_id", _general_id_action)
    register_action("general_health", _general_health_action)
    register_action("general_toggle_auto_reaction", _general_toggle_auto_reaction_action)
    register_action(
        "general_toggle_intelligent_reaction",
        _general_toggle_intelligent_reaction_action,
    )
    register_input("general", "intelligent_reaction_probability", {
        "handler": _general_intelligent_reaction_probability_handler,
        "prompt": (
            "**Reaction Probability**\n\n"
            "Enter a whole number from 0 to 100 (0 never reacts, 100 always reacts):\n\n"
            "_Reply below._"
        ),
    })
    register_input("settings", "auto_close_delay", {
        "handler": _settings_auto_close_delay_handler,
        "prompt": "**Auto-close Delay**\n\nEnter delay in seconds (5-3600):\n\n_Reply below._",
    })
    register_input("settings", "max_deep_save_mb", {
        "handler": _settings_max_deep_save_mb_handler,
        "prompt": "**Max Deep Save**\n\nEnter max size in MB (1-500):\n\n_Reply below._",
    })
    register_input("settings", "delete_batch_size", {
        "handler": _settings_delete_batch_size_handler,
        "prompt": "**Delete Batch Size**\n\nEnter batch size (1-100):\n\n_Reply below._",
    })
    register_input("settings", "log_retention_days", {
        "handler": _settings_log_retention_handler,
        "prompt": "**Log Retention**\n\nEnter retention in days (1-365):\n\n_Reply below._",
    })
    register_input("settings", "panel_timeout_seconds", {
        "handler": _settings_panel_timeout_handler,
        "prompt": "**Panel Timeout**\n\nEnter timeout in seconds (30-3600):\n\n_Reply below._",
    })


async def _general_ping_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    return "General", "PONG", _build_general_buttons()


async def _general_toggle_auto_reaction_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """Toggle the fixed Auto-Reaction setting and re-render the General panel.

    Enabling it turns Intelligent Reaction OFF (the two modes are mutually
    exclusive) — the label above the buttons reflects the resulting pair.
    """
    from backend.services import settings_service

    settings_service.toggle_auto_reaction()
    enabled = settings_service.is_auto_reaction_enabled()
    notice = (
        f"**General**\n\nAuto-Reaction is now "
        f"{sym.label(sym.OP_SAVE, 'ON') if enabled else sym.label(sym.OP_CLOSE, 'OFF')}."
    )
    if enabled:
        notice += " Intelligent Reaction was turned OFF."
    return "General", notice, _build_general_buttons()


async def _general_toggle_intelligent_reaction_action(
    event, extra: str, chat_id: int,
) -> tuple[str, str, list] | None:
    """Toggle the AI-driven Intelligent Reaction setting.

    Enabling it turns the fixed Auto-Reaction OFF (the two modes are mutually
    exclusive). The AI evaluates each outgoing message only while this setting
    is ON; nothing reacts as a side effect of the click itself.
    """
    from backend.services import settings_service

    settings_service.toggle_intelligent_reaction()
    enabled = settings_service.is_intelligent_reaction_enabled()
    notice = (
        f"**General**\n\nIntelligent Reaction is now "
        f"{sym.label(sym.OP_SAVE, 'ON') if enabled else sym.label(sym.OP_CLOSE, 'OFF')}."
    )
    if enabled:
        notice += " Auto-Reaction was turned OFF."
    return "General", notice, _build_general_buttons()


async def _general_intelligent_reaction_probability_handler(
    text, chat_id, msg_id, inline_chat_id, inline_msg_id,
):
    """Store the owner's fixed reaction probability (0–100 inclusive).

    Validated before the write; a rejected database write is reported honestly
    and leaves the effective value untouched (strict setter).
    """
    from backend.services import settings_service
    from backend.helper.inline_engine import _self_client

    raw = (text or "").strip().rstrip("%").strip()
    if raw.isdigit() and 0 <= int(raw) <= 100:
        percent = int(raw)
        if settings_service.set_intelligent_reaction_probability(percent):
            body = f"Reaction probability set to {percent}%"
        else:
            body = "Could not save the reaction probability; it was left unchanged."
    else:
        body = "Please enter a whole number between 0 and 100. Nothing was changed."

    helper = get_client()
    if helper and inline_chat_id and inline_msg_id:
        try:
            await helper.edit_message(inline_chat_id, inline_msg_id, body)
        except Exception as exc:
            logger.warning("settings intelligent_reaction_probability inline edit failed: %s", exc)
    if _self_client:
        try:
            await _self_client.delete_messages(chat_id, [msg_id])
        except Exception:
            pass


async def _general_id_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    from backend.helper.inline_engine import _self_client
    client = _self_client
    body_lines = []
    try:
        event_chat_id = chat_id or getattr(event, "chat_id", 0) or 0
        event_msg_id = getattr(event, "message_id", 0) or 0

        body_lines.append("**Current Chat**")
        body_lines.append(f"Chat ID: `{event_chat_id}`")

        chat_type = "Unknown"
        chat_name = ""
        if client and event_chat_id:
            try:
                entity = await client.get_entity(event_chat_id)
                # The shared classifier reads Telegram's OWN flags. A Channel is
                # either a broadcast channel or a supergroup (never both), and a
                # basic group is not a supergroup.
                chat_type = _PEER_TYPE_LABELS.get(
                    classify_entity(entity), "Unknown",
                )
                name_parts = []
                for attr in ("title", "first_name"):
                    val = getattr(entity, attr, "")
                    if val:
                        name_parts.append(val)
                last = getattr(entity, "last_name", "")
                if last:
                    name_parts.append(last)
                chat_name = " ".join(name_parts).strip()
            except Exception:
                pass
        body_lines.append(f"Type: {chat_type}")
        if chat_name:
            body_lines.append(f"Name: {chat_name}")
        body_lines.append("")

        body_lines.append("**Current Message**")
        if event_msg_id:
            body_lines.append(f"Message ID: `{event_msg_id}`")
        else:
            body_lines.append("Message ID: Unavailable")
        body_lines.append(f"Chat ID: `{event_chat_id}`")

        if client and event_chat_id and event_msg_id:
            try:
                msg = await client.get_messages(event_chat_id, ids=event_msg_id)
                if msg is not None and msg.fwd_from:
                    fwd = msg.fwd_from
                    fwd_chat_id = getattr(fwd, "from_id", None)
                    fwd_msg_id = getattr(fwd, "channel_post", None) or getattr(fwd, "msg_id", None)
                    fwd_name = getattr(fwd, "from_name", "") or ""
                    body_lines.append("")
                    body_lines.append("**Forward Source**")
                    has_fwd_info = False
                    if fwd_name:
                        body_lines.append(f"From: {fwd_name}")
                        has_fwd_info = True
                    if fwd_chat_id:
                        fwd_cid = getattr(fwd_chat_id, "channel_id", None) or getattr(fwd_chat_id, "user_id", None) or fwd_chat_id
                        body_lines.append(f"Source Chat ID: `{fwd_cid}`")
                        has_fwd_info = True
                    if fwd_msg_id:
                        body_lines.append(f"Source Message ID: `{fwd_msg_id}`")
                        has_fwd_info = True
                    if not has_fwd_info:
                        body_lines.append("Unavailable")
            except Exception:
                pass
        body_lines.append("")

        body_lines.append("**Reply Context**")
        reply_to_msg_id = getattr(event, "_reply_to_msg_id", None)
        if reply_to_msg_id is None:
            cq_msg = getattr(event, "message", None)
            if cq_msg is not None:
                reply_to_msg_id = getattr(cq_msg, "reply_to_msg_id", None)
        if not reply_to_msg_id:
            orig = getattr(event, "original_update", None)
            if orig is not None:
                reply_to_msg_id = getattr(orig, "msg_id", None)
        if reply_to_msg_id:
            body_lines.append(f"Reply To Msg ID: `{reply_to_msg_id}`")
            if client:
                try:
                    reply = await client.get_messages(event_chat_id, ids=reply_to_msg_id)
                    if reply:
                        body_lines.append(f"Reply Chat ID: `{reply.chat_id}`")
                        body_lines.append(f"Reply Sender ID: `{reply.sender_id}`")
                        if reply.text:
                            preview = reply.text[:100].replace("\n", " ")
                            body_lines.append(f"Preview: {preview}")
                        if reply.fwd_from:
                            body_lines.append("_(reply is a forwarded message)_")
                except Exception:
                    body_lines.append("_(reply message unavailable)_")
        else:
            body_lines.append("No reply context.")
    except Exception as exc:
        body_lines.append(f"Error: {exc}")
    return "Chat & Message IDs", "\n".join(body_lines), _build_general_buttons()


async def _general_health_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    snap = health.snapshot()
    report = _build_health_report(snap)
    builder = InlinePanelBuilder()
    builder.add_row("Refresh", "action:health_refresh")
    return "Health Dashboard", report, builder.build()


async def _health_refresh_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    snap = health.snapshot()
    report = _build_health_report(snap)
    builder = InlinePanelBuilder()
    builder.add_row("Refresh", "action:health_refresh")
    return "Health Dashboard", report, builder.build()


async def _context_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    from backend.helper.inline_engine import _self_client
    from backend.helper.target_context import get_target
    client = _self_client
    owner_id = 0
    try:
        from backend.helper.inline_engine import _owner_id
        owner_id = _owner_id
    except Exception:
        pass
    ctx = get_target(owner_id)
    if ctx is None or ctx.kind != "reply":
        return "Context panel", "No replied message context.", []
    body_lines = []
    try:
        reply = await client.get_messages(ctx.reply_chat_id, ids=ctx.reply_msg_id)
        if reply is None:
            return "Context Panel", "The replied message no longer exists.", []
        body_lines.append(f"**Chat ID:** `{ctx.reply_chat_id}`")
        body_lines.append(f"**Msg ID:** `{ctx.reply_msg_id}`")
        body_lines.append(f"**Sender ID:** `{reply.sender_id}`")
        sender = await reply.get_sender()
        if sender:
            name = " ".join(p for p in [getattr(sender, "first_name", ""), getattr(sender, "last_name", "")] if p).strip()
            if name:
                body_lines.append(f"**Sender:** {name}")
        body_lines.append(f"**Date:** {reply.date.strftime('%Y-%m-%d %H:%M') if reply.date else 'N/A'}")
        if reply.text:
            preview = reply.text[:200].replace("\n", " ")
            body_lines.append(f"**Text:** {preview}")
        has_media = reply.media is not None
        body_lines.append(f"**Has media:** {'Yes' if has_media else 'No'}")
        if has_media:
            from backend.services.save_service import detect_media_type, extract_file_name
            media_type = detect_media_type(getattr(reply.media, "document", None) and getattr(reply.media.document, "mime_type", "") or "")
            body_lines.append(f"**Media type:** {media_type}")
            file_name = extract_file_name(reply.media)
            if file_name:
                body_lines.append(f"**File:** `{file_name}`")
    except Exception as exc:
        body_lines.append(f"Error: {exc}")
    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_SAVE, "Deep Save"), "action:save_reply", PRIMARY)
    return "Context Panel", "\n".join(body_lines), builder.build()


async def _context_inline_builder(event, extra: str) -> list:
    result = await _context_panel_handler(event, extra)
    if result is None:
        return [render("Context Panel", "No context.", [])]
    title, body, buttons = result
    return [render(title, body, buttons)]


async def _health_panel_handler(event, extra: str) -> tuple[str, str, list] | None:
    snap = health.snapshot()
    report = _build_health_report(snap)
    builder = InlinePanelBuilder()
    builder.add_row("Refresh", "action:health_refresh")
    return "Health Dashboard", report, builder.build()


async def _health_inline_builder(event, extra: str) -> list:
    snap = health.snapshot()
    report = _build_health_report(snap)
    builder = InlinePanelBuilder()
    builder.add_row("Refresh", "action:health_refresh")
    return [render("Health Dashboard", report, builder.build())]


def _indicator(ok: bool) -> str:
    return "OK" if ok else "FAIL"


def _format_age(ts: float) -> str:
    if not ts:
        return "never"
    import time as _time
    age = _time.time() - ts
    if age < 60:
        return f"{int(age)}s ago"
    if age < 3600:
        return f"{int(age / 60)}m ago"
    return f"{int(age / 3600)}h ago"


def _build_health_report(snap: dict) -> str:
    lines = ["**Health Dashboard**\n"]
    telegram_ok = snap.get("telegram_connected", False)
    lines.append(f"{_indicator(telegram_ok)} **Telegram**: {'Connected' if telegram_ok else 'Disconnected'}")
    lines.append(f"   Last event: {_format_age(snap.get('last_telethon_event', 0))}")
    lines.append(f"   Last update: {_format_age(snap.get('last_update', 0))}")
    lines.append(f"   Last dispatch: {_format_age(snap.get('last_event_dispatch', 0))}")
    lines.append(f"   Last RPC: {_format_age(snap.get('last_rpc', 0))}")
    lines.append(f"   Last callback: {_format_age(snap.get('last_callback', 0))}")
    lines.append(f"   Last heartbeat: {_format_age(snap.get('last_heartbeat', 0))}")
    lines.append("")
    supervisor_ok = snap.get("supervisor_running", False)
    lines.append(f"{_indicator(supervisor_ok)} **Supervisor**: {'Running' if supervisor_ok else 'Stopped'}")
    lines.append(f"   State: {snap.get('runtime_state', 'unknown')}")
    lines.append(f"   Recovery cooldown: {snap.get('recovery_cooldown', False)}")
    lines.append("")
    failsafe_ok = snap.get("failsafe_running", False)
    lines.append(f"{_indicator(failsafe_ok)} **Failsafe**: {'Running' if failsafe_ok else 'Stopped'}")
    lines.append("")
    keepalive_ok = snap.get("keepalive_running", False)
    lines.append(f"{_indicator(keepalive_ok)} **Keepalive**: {'Running' if keepalive_ok else 'Stopped'}")
    lines.append("")
    bio_ok = snap.get("bio_engine_running", False)
    lines.append(f"{_indicator(bio_ok)} **Bio Engine**: {'Running' if bio_ok else 'Stopped'}")
    lines.append("")
    username_ok = snap.get("username_engine_running", False)
    lines.append(f"{_indicator(username_ok)} **Username Engine**: {'Running' if username_ok else 'Stopped'}")
    lines.append("")
    panel_count = snap.get("active_panels", 0)
    session_count = snap.get("session_count", 0)
    timer_count = snap.get("timer_count", 0)
    lines.append(f"**Panels**: {panel_count} active, {session_count} sessions, {timer_count} timers")
    lines.append("")
    event_count = snap.get("event_count", 0)
    error_count = snap.get("error_count", 0)
    avg_ms = snap.get("avg_event_ms", 0)
    lines.append(f"**Events**: {event_count} total, {error_count} errors, avg {avg_ms:.1f}ms")
    lines.append("")
    mem_mb = snap.get("memory_mb", 0)
    lines.append(f"**Memory**: {mem_mb:.1f} MB")
    cpu_s = snap.get("cpu_seconds", None)
    if cpu_s is not None:
        lines.append(f"   CPU: {cpu_s:.2f}s")
    return "\n".join(lines)


async def _safe_edit(event, text: str) -> None:
    parts = _diag_runtime.split_message(text)
    for i, part in enumerate(parts):
        if i == 0:
            await event.edit(part)
        else:
            await event.reply(part)


def register(client, owner_id: int):
    try:
        _register_panels()
        register_panel("menu", _menu_panel_handler, parent="menu", title="LifeOS")
        register_inline_builder("menu", _menu_inline_builder)
        register_panel("profile", _profile_panel_handler, parent="menu", title="Profile")
        register_inline_builder("profile", _profile_inline_builder)
        register_panel("cipher", _cipher_panel_handler, parent="menu", title="Cipher")
        register_inline_builder("cipher", _cipher_inline_builder)
        register_panel("context", _context_panel_handler, parent="menu", title="Context Panel")
        register_panel("health", _health_panel_handler, parent="menu", title="Health Dashboard")
        register_inline_builder("health", _health_inline_builder)
        register_inline_builder("context", _context_inline_builder)
        register_action("health_refresh", _health_refresh_action)
    except Exception as exc:
        logger.warning("Inline builder registration failed: %s", exc)

    # The ONE text command is matched by EXACT EQUALITY on the raw outgoing
    # text — no Telethon pattern, no regex anywhere in command routing
    # (INVESTIGATION.md §24.10.1). Only the literal word opens the panel; the
    # decorative Glass UI font is render-time only and can never influence
    # the match.
    @client.on(events.NewMessage(outgoing=True))
    async def menu_cmd(event):
        if not is_owner(event, owner_id):
            return
        if getattr(event, "raw_text", None) != "Menu":
            return

        helper = get_client()
        if helper is None:
            text, _ = render_edit("LifeOS", "Choose a category:", _build_menu_buttons())
            await rpc_await(event.edit(text), timeout=_RPC_T, label="menu.no_helper_edit")
            return

        try:
            await rpc_await(event.delete(), timeout=_RPC_T, label="menu.delete")
            await rpc_await(send_inline_panel(client, event.chat_id, "menu"), timeout=_RPC_T, label="menu.send_inline")
        except Exception as exc:
            logger.warning("menu inline send failed: %s", exc)
            try:
                text, _ = render_edit("LifeOS", "Choose a category:", _build_menu_buttons())
                await rpc_await(event.edit(text), timeout=_RPC_T, label="menu.fallback_edit")
            except Exception:
                pass
