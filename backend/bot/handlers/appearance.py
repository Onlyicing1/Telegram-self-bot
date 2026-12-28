"""Appearance — Glass UI personalization panels.

Two sections, one navigation level apart from the main menu:

* **Header Customization** — the shared static header title/description.
* **Page Text Customization** — title/body overrides for the main pages that
  are reachable as top-level categories from the main menu.

Everything is persisted through the existing singleton settings service
(`settings_service` → `panel_settings_repository` → `panel_settings`) and
applied by `appearance_service` at the panel render boundary, so no page
handler knows about customization and no second settings framework exists.

Owner input reuses the EXISTING pending-input listener. The inline panel is
edited only by the Helper Bot through its own inline-message identifier; this
module never creates a client, a listener, an update loop, a second panel
message, or a self-client editing fallback.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from backend.helper import (
    InlinePanelBuilder,
    register_action,
    register_input,
    register_panel,
)
from backend.helper import symbols as sym
from backend.helper.styles import PRIMARY
from backend.services import appearance_service, settings_service

logger = logging.getLogger(__name__)

_PANEL = "appearance"
_HEADER_PANEL = "appearance_header"
_PAGES_PANEL = "appearance_pages"
_PAGE_PANEL = "appearance_page"
_VIDEO_PANEL = "appearance_video"
_DOWNLOAD_CHUNK = 256 * 1024


# ── Small shared pieces ──────────────────────────────────────────────────────

def _on_off(value: bool) -> str:
    return sym.label(sym.OP_SAVE, "ON") if value else sym.label(sym.OP_STOP, "OFF")


def _custom(value: bool) -> str:
    return sym.STATE_COMPLETED if value else sym.SEPARATOR


def _nav(builder: InlinePanelBuilder, back: str) -> None:
    builder.add_buttons(
        (sym.label(sym.OP_BACK, "Back"), back),
        (sym.label(sym.OP_HOME, "Home"), "panel:_nav:home"),
    )
    builder.add_row(sym.label(sym.OP_CLOSE, "Close"), "panel:_nav:close")


def _raw_text(title: str, body: str) -> str:
    if title and body:
        return f"**{title}**\n\n{body}"
    if title:
        return f"**{title}**"
    return body or ""


# ── Home ─────────────────────────────────────────────────────────────────────

async def _home(event, extra: str) -> tuple[str, str, list] | None:
    header_set = bool(
        settings_service.appearance_header_title()
        or settings_service.appearance_header_body()
    )
    customized = appearance_service.customized_page_count()
    preview = appearance_service.preview_status()
    body = "\n".join([
        f"{sym.OP_EDIT} **Header:** {_on_off(header_set)}",
        f"{sym.PANEL_HEADING} **Pages customized:** {customized} / "
        f"{len(appearance_service.MAIN_PAGE_IDS)}",
        f"{sym.MEDIA_VIDEO} **Preview video:** {_on_off(preview['enabled'])}"
        f" {sym.SEPARATOR} {'video selected' if preview['stored'] else 'no video'}",
        "",
        "_Customization applies to the main pages only. Operational results, "
        "confirmations and pickers keep their own text._",
    ])
    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_EDIT, "Header Customization"), f"panel:{_HEADER_PANEL}", PRIMARY)
    builder.add_row(sym.label(sym.PANEL_HEADING, "Page Text"), f"panel:{_PAGES_PANEL}", PRIMARY)
    builder.add_row(sym.label(sym.MEDIA_VIDEO, "Preview Video"), f"panel:{_VIDEO_PANEL}", PRIMARY)
    _nav(builder, "panel:_nav:home")
    return "Appearance", body, builder.build()


# ── Header ───────────────────────────────────────────────────────────────────

def _header_view(notice: str = "") -> tuple[str, str, list]:
    title = settings_service.appearance_header_title()
    body = settings_service.appearance_header_body()
    lines = [
        f"**Title:** {title or '_default_'}",
        f"**Description:** {body or '_default_'}",
        "",
        f"_Limits: title {appearance_service.TITLE_LIMIT} characters, "
        f"description {appearance_service.BODY_LIMIT}._",
    ]
    if notice:
        lines.extend(["", notice])
    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_EDIT, "Edit title"), f"input:{_PANEL}:header_title", PRIMARY)
    builder.add_row(sym.label(sym.OP_EDIT, "Edit description"), f"input:{_PANEL}:header_body", PRIMARY)
    builder.add_row(sym.label(sym.OP_REFRESH, "Reset title"), "action:appearance_reset_header:title", PRIMARY)
    builder.add_row(sym.label(sym.OP_REFRESH, "Reset description"), "action:appearance_reset_header:body", PRIMARY)
    builder.add_row(sym.label(sym.OP_REFRESH, "Reset both"), "action:appearance_reset_header:both", PRIMARY)
    _nav(builder, f"panel:{_PANEL}")
    return "Header Customization", "\n".join(lines), builder.build()


async def _header_panel(event, extra: str) -> tuple[str, str, list] | None:
    return _header_view()


# ── Page text ────────────────────────────────────────────────────────────────

def _pages_view(notice: str = "") -> tuple[str, str, list]:
    builder = InlinePanelBuilder()
    for page_id in appearance_service.MAIN_PAGE_IDS:
        state = appearance_service.page_state(page_id)
        mark = _custom(state["custom_title"] or state["custom_body"])
        builder.add_row(
            f"{mark} {state['default_title']}",
            f"panel:{_PAGE_PANEL}:{page_id}",
            PRIMARY,
        )
    body = (
        f"{sym.PANEL_HEADING} Main pages are customizable independently.\n"
        "Only their home view changes; results and confirmations do not."
    )
    if notice:
        body = f"{body}\n\n{notice}"
    _nav(builder, f"panel:{_PANEL}")
    return "Page Text", body, builder.build()


async def _pages_panel(event, extra: str) -> tuple[str, str, list] | None:
    return _pages_view()


def _page_view(page_id: str, notice: str = "") -> tuple[str, str, list] | None:
    if not appearance_service.is_eligible(page_id):
        return None
    state = appearance_service.page_state(page_id)
    body_text = state["body"] or "_This page renders live content; a custom body is shown above it._"
    lines = [
        f"**Page:** {state['default_title']} (`{page_id}`)",
        f"**Title:** {state['title']}",
        f"**Body:** {body_text}",
        "",
        f"{_custom(state['custom_title'])} title customized",
        f"{_custom(state['custom_body'])} body customized",
    ]
    if notice:
        lines.extend(["", notice])
    builder = InlinePanelBuilder()
    builder.add_row(
        sym.label(sym.OP_EDIT, "Edit title"),
        f"input:{_PANEL}:page_title:{page_id}",
        PRIMARY,
    )
    builder.add_row(
        sym.label(sym.OP_EDIT, "Edit body"),
        f"input:{_PANEL}:page_body:{page_id}",
        PRIMARY,
    )
    builder.add_row(
        sym.label(sym.OP_REFRESH, "Reset title"),
        f"action:appearance_reset_page:{page_id}:title",
        PRIMARY,
    )
    builder.add_row(
        sym.label(sym.OP_REFRESH, "Reset body"),
        f"action:appearance_reset_page:{page_id}:body",
        PRIMARY,
    )
    builder.add_row(
        sym.label(sym.OP_REFRESH, "Reset page"),
        f"action:appearance_reset_page:{page_id}:all",
        PRIMARY,
    )
    _nav(builder, f"panel:{_PAGES_PANEL}")
    return state["default_title"], "\n".join(lines), builder.build()


async def _page_panel(event, extra: str) -> tuple[str, str, list] | None:
    result = _page_view((extra or "").strip())
    if result is not None:
        return result
    return _pages_view(notice=f"{sym.STATE_FAILED} Unknown page.")


# ── Actions ──────────────────────────────────────────────────────────────────

async def _reset_header(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    _ok, notice = appearance_service.reset_header((extra or "").strip())
    return _header_view(notice=notice)


async def _reset_page(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    parts = (extra or "").split(":", 1)
    page_id = parts[0].strip()
    field = parts[1].strip() if len(parts) > 1 else "all"
    _ok, notice = appearance_service.reset_page_text(page_id, field)
    view = _page_view(page_id, notice=notice)
    if view is None:
        return _pages_view(notice=f"{sym.STATE_FAILED} Unknown page.")
    return view


# ── Preview video ────────────────────────────────────────────────────────────

def _video_view(
    gallery: dict[str, Any] | None = None,
    notice: str = "",
) -> tuple[str, str, list]:
    """Render the selected-video gallery from RAM selection + Storage listing."""
    state = appearance_service.preview_status()
    items = list((gallery or {}).get("items") or [])
    known = bool(gallery and gallery.get("known"))
    limit = appearance_service.MAX_GALLERY_VIDEOS
    count = len(items) if known else (1 if state["stored"] else 0)
    mode = "video preview" if state["active"] else (
        "video selected (waiting for public HTTPS URL)"
        if state["stored"] and state["enabled"] else "text only"
    )
    lines = [
        f"{sym.MEDIA_VIDEO} **Preview:** {_on_off(state['enabled'])}",
        f"**Mode:** {mode}",
        f"{sym.PANEL_HEADING} **Videos:** {count} / {limit}"
        + ("" if known else f" {sym.SEPARATOR} not listed yet"),
    ]
    active_index = next(
        (index for index, item in enumerate(items, 1) if item.get("active")), 0
    )
    if active_index:
        lines.append(f"{sym.STATE_COMPLETED} **Selected:** video {active_index}")
    elif state["stored"]:
        lines.append(
            f"{sym.STATE_WARNING} **Selected:** saved key is not in the gallery"
        )
    else:
        lines.append(f"{sym.SEPARATOR} **Selected:** none")

    warnings: list[str] = []
    if not state["storage"]:
        warnings.append(f"{sym.STATE_WARNING} {appearance_service.storage_help()}")
    if gallery is not None and gallery.get("error") and state["storage"]:
        warnings.append(str(gallery["error"]))
    if gallery is not None and gallery.get("missing_selected"):
        warnings.append(
            f"{sym.STATE_WARNING} The selected video is no longer in storage; "
            "delivery will fail until another video is chosen."
        )
    if state.get("last_error"):
        warnings.append(
            f"{sym.STATE_FAILED} Last Helper delivery error: {state['last_error']}"
        )
    if warnings:
        lines.extend(["", *warnings])

    builder = InlinePanelBuilder()
    builder.add_row(
        sym.label(sym.OP_UPLOAD, "Upload Video"),
        f"input:{_PANEL}:video",
        PRIMARY,
    )
    builder.add_row(
        sym.label(sym.OP_SAVE, "Toggle Preview"),
        "action:appearance_toggle_video_preview",
        PRIMARY,
    )
    if state["stored"]:
        builder.add_row(
            sym.label(sym.OP_DELETE, "Clear Selection"),
            "action:appearance_clear_video",
            PRIMARY,
        )
    for index, item in enumerate(items, 1):
        token = item["token"]
        mark = sym.STATE_COMPLETED if item.get("active") else sym.SEPARATOR
        builder.add_buttons(
            (f"{mark} Video {index}", f"action:appearance_select_video:{token}"),
            (sym.label(sym.OP_DELETE, "Delete"), f"action:appearance_delete_video:{token}"),
        )
    if notice:
        lines.extend(["", notice])
    _nav(builder, f"panel:{_PANEL}")
    return "Preview Video", "\n".join(lines), builder.build()


async def _video_panel(event, extra: str) -> tuple[str, str, list] | None:
    return _video_view(await appearance_service.gallery())


async def _video_after(notice: str = "") -> tuple[str, str, list]:
    return _video_view(await appearance_service.gallery(), notice=notice)


async def _toggle_video(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    _ok, notice = appearance_service.toggle_video_preview()
    return await _video_after(notice=notice)


async def _select_video(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    _ok, notice = await appearance_service.select_video((extra or "").strip())
    return await _video_after(notice=notice)


async def _delete_video(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    _ok, notice = await appearance_service.delete_video((extra or "").strip())
    return await _video_after(notice=notice)


async def _clear_video(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    _ok, notice = await appearance_service.clear_video_selection()
    return await _video_after(notice=notice)


def _message_media(event) -> Any:
    message = getattr(event, "message", None)
    return getattr(message, "media", None) or getattr(event, "media", None)


def _declared_mime(event) -> str:
    message = getattr(event, "message", None)
    document = getattr(message, "document", None)
    value = getattr(document, "mime_type", "") if document is not None else ""
    return str(value or "").strip().lower()


async def _download_video_bounded(event) -> tuple[bytes | None, str]:
    """Stream the owner's video with a hard cap on RECEIVED bytes."""
    media = _message_media(event)
    if media is None:
        return None, (
            f"{sym.STATE_FAILED} Send an MP4 video as a video or document."
        )
    client = getattr(event, "client", None)
    if client is None or not hasattr(client, "iter_download"):
        return None, f"{sym.STATE_FAILED} The video could not be read."

    limit = appearance_service.MAX_VIDEO_BYTES
    buffer = bytearray()
    stream = client.iter_download(media, chunk_size=_DOWNLOAD_CHUNK)
    try:
        async for chunk in stream:
            if not chunk:
                continue
            if len(buffer) + len(chunk) > limit:
                return None, (
                    f"{sym.STATE_FAILED} That file is larger than "
                    f"{appearance_service.MAX_VIDEO_MB} MB. The upload was "
                    "stopped at the limit and nothing was stored."
                )
            buffer.extend(chunk)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("[APPEARANCE] bounded video download failed: %s", exc)
        return None, f"{sym.STATE_FAILED} The video could not be downloaded."
    finally:
        close = getattr(stream, "aclose", None)
        if close is not None:
            try:
                await close()
            except Exception:  # noqa: BLE001
                pass
    if not buffer:
        return None, f"{sym.STATE_FAILED} That file is empty."
    return bytes(buffer), ""


async def _video_input(
    text, chat_id, msg_id, inline_chat_id, inline_msg_id,
    extra: str = "", inline_id=None, event=None,
):
    """Take the owner's video from the EXISTING input listener."""
    data, notice = await _download_video_bounded(event)
    if data is None:
        await _paint_input(inline_id, await _video_after(notice=notice))
        return
    try:
        _ok, notice = await appearance_service.install_video(
            data, _declared_mime(event),
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("[APPEARANCE] video input failed: %s", exc)
        notice = f"{sym.STATE_FAILED} That upload could not be processed."
    await _paint_input(inline_id, await _video_after(notice=notice))


# ── Owner input (existing listener; Helper Bot is the only editor) ───────────

async def _paint_input(inline_id, view: tuple[str, str, list]) -> bool:
    """Render an input result onto the SAME panel, through the Helper Bot only."""
    from backend.helper.client import get_client
    from backend.helper.panel_edit import ExistingPanelEditor

    title, body, buttons = view
    editor = ExistingPanelEditor(inline_id=inline_id, helper=get_client())
    if not editor.available:
        logger.warning(
            "[APPEARANCE] panel edit unavailable — the setting was applied but the "
            "panel could not be repainted (no Helper Bot inline identifier)"
        )
        return False
    return await editor.edit(_raw_text(title, body), buttons=buttons)


async def _header_title_input(
    text, chat_id, msg_id, inline_chat_id, inline_msg_id,
    extra: str = "", inline_id=None, event=None,
):
    _ok, notice = appearance_service.set_header("title", text)
    await _paint_input(inline_id, _header_view(notice=notice))


async def _header_body_input(
    text, chat_id, msg_id, inline_chat_id, inline_msg_id,
    extra: str = "", inline_id=None, event=None,
):
    _ok, notice = appearance_service.set_header("body", text)
    await _paint_input(inline_id, _header_view(notice=notice))


async def _page_title_input(
    text, chat_id, msg_id, inline_chat_id, inline_msg_id,
    extra: str = "", inline_id=None, event=None,
):
    page_id = (extra or "").strip()
    _ok, notice = appearance_service.set_page_text(page_id, "title", text)
    view = _page_view(page_id, notice=notice)
    if view is None:
        view = _pages_view(notice=f"{sym.STATE_FAILED} Unknown page.")
    await _paint_input(inline_id, view)


async def _page_body_input(
    text, chat_id, msg_id, inline_chat_id, inline_msg_id,
    extra: str = "", inline_id=None, event=None,
):
    page_id = (extra or "").strip()
    _ok, notice = appearance_service.set_page_text(page_id, "body", text)
    view = _page_view(page_id, notice=notice)
    if view is None:
        view = _pages_view(notice=f"{sym.STATE_FAILED} Unknown page.")
    await _paint_input(inline_id, view)


# ── Registration (no listener, no client, no loop) ───────────────────────────

def register(client, owner_id: int) -> None:
    register_panel(_PANEL, _home, parent="menu", title="Appearance")
    register_panel(_HEADER_PANEL, _header_panel, parent=_PANEL, title="Header Customization")
    register_panel(_PAGES_PANEL, _pages_panel, parent=_PANEL, title="Page Text")
    register_panel(_PAGE_PANEL, _page_panel, parent=_PAGES_PANEL, title="Page Text")
    register_panel(_VIDEO_PANEL, _video_panel, parent=_PANEL, title="Preview Video")

    register_action("appearance_reset_header", _reset_header)
    register_action("appearance_reset_page", _reset_page)
    register_action("appearance_toggle_video_preview", _toggle_video)
    register_action("appearance_select_video", _select_video)
    register_action("appearance_delete_video", _delete_video)
    register_action("appearance_clear_video", _clear_video)

    register_input(_PANEL, "header_title", {
        "handler": _header_title_input,
        "prompt": (
            f"{sym.OP_EDIT} **Header title**\n\nSend the new title "
            f"(max {appearance_service.TITLE_LIMIT} characters):\n\n_Send it below._"
        ),
        "back": f"panel:{_HEADER_PANEL}",
    })
    register_input(_PANEL, "header_body", {
        "handler": _header_body_input,
        "prompt": (
            f"{sym.OP_EDIT} **Header description**\n\nSend the new description "
            f"(max {appearance_service.BODY_LIMIT} characters):\n\n_Send it below._"
        ),
        "back": f"panel:{_HEADER_PANEL}",
    })
    register_input(_PANEL, "page_title", {
        "handler": _page_title_input,
        "prompt": (
            f"{sym.OP_EDIT} **Page title**\n\nSend the new title "
            f"(max {appearance_service.TITLE_LIMIT} characters):\n\n_Send it below._"
        ),
        "back": f"panel:{_PAGES_PANEL}",
    })
    register_input(_PANEL, "page_body", {
        "handler": _page_body_input,
        "prompt": (
            f"{sym.OP_EDIT} **Page body**\n\nSend the new body "
            f"(max {appearance_service.BODY_LIMIT} characters):\n\n_Send it below._"
        ),
        "back": f"panel:{_PAGES_PANEL}",
    })
    register_input(_PANEL, "video", {
        "handler": _video_input,
        "prompt": (
            f"{sym.MEDIA_VIDEO} **Preview video**\n\nSend an MP4 video "
            f"(max {appearance_service.MAX_VIDEO_MB} MB).\n\n"
            "_The Helper Bot attaches the stored video to the panel through "
            "its public HTTPS video URL; Telegram fetches it directly. "
            f"Up to {appearance_service.MAX_GALLERY_VIDEOS} videos are kept._\n\n"
            "_Send it below._"
        ),
        "back": f"panel:{_VIDEO_PANEL}",
    })
    logger.info("[APPEARANCE] panels registered for owner=%s", owner_id)
