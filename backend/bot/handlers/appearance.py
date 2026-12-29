"""Appearance — Glass UI personalization panels.

Three sections, one navigation level apart from the main menu:

* **Header Customization** — the shared static header title/description.
* **Page Text Customization** — title/body overrides for the main pages that
  are reachable as top-level categories from the main menu.
* **Preview Image** — an independent enable/disable switch plus a bounded
  gallery (at most ``MAX_GALLERY_IMAGES`` original images and videos) whose
  objects are listed from Storage itself, with per-item selection and
  deletion. Images are delivered through Telegram's photo result; videos are
  delivered through a bot-scoped Telegram document identifier.

Everything is persisted through the existing singleton settings service
(`settings_service` → `panel_settings_repository` → `panel_settings`) and
applied by `appearance_service` at the panel render boundary, so no page
handler knows about customization and no second settings framework exists.

Owner input reuses the EXISTING pending-input listener. The inline panel is
edited only by the Helper Bot through its own inline-message identifier; this
module never creates a client, a listener, an update loop, a second panel
message, or a self-client editing fallback. The uploaded media is streamed
through Telethon's own download iterator into a strictly bounded in-memory
buffer, so a reported file size cannot exceed the image ceiling or Telegram's
video upload ceiling. Video bytes are never transcoded, resized or degraded.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from backend.bot.handlers.guard import is_owner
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
_PREVIEW_PANEL = "appearance_preview"

#: Bytes requested per download round trip. The cap is enforced on the bytes
#: actually received, so this only bounds the overshoot of one chunk.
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
    preview = appearance_service.preview_status()
    customized = appearance_service.customized_page_count()
    selected = "no media"
    if preview["stored"]:
        selected = "video selected" if preview.get("kind") == "video" else "image selected"
    body = "\n".join([
        f"{sym.OP_EDIT} **Header:** {_on_off(header_set)}",
        f"{sym.PANEL_HEADING} **Pages customized:** {customized} / "
        f"{len(appearance_service.MAIN_PAGE_IDS)}",
        f"{sym.MEDIA_PHOTO} **Preview:** {_on_off(preview['enabled'])}"
        f" {sym.SEPARATOR} {selected}",
        "",
        "_Customization applies to the main pages only. Operational results, "
        "confirmations and pickers keep their own text._",
    ])
    builder = InlinePanelBuilder()
    builder.add_row(sym.label(sym.OP_EDIT, "Header Customization"), f"panel:{_HEADER_PANEL}", PRIMARY)
    builder.add_row(sym.label(sym.PANEL_HEADING, "Page Text"), f"panel:{_PAGES_PANEL}", PRIMARY)
    builder.add_row(sym.label(sym.MEDIA_PHOTO, "Preview Image"), f"panel:{_PREVIEW_PANEL}", PRIMARY)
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


# ── Preview image gallery ────────────────────────────────────────────────────

def _preview_view(
    gallery: dict[str, Any] | None = None,
    notice: str = "",
) -> tuple[str, str, list]:
    """Render the gallery state. ``gallery=None`` means "not listed yet"."""
    state = appearance_service.preview_status()
    items = list((gallery or {}).get("items") or [])
    known = bool(gallery and gallery.get("known"))
    limit = appearance_service.MAX_GALLERY_IMAGES
    count = len(items) if known else (1 if state["stored"] else 0)
    has_video = any(item.get("kind") == "video" for item in items) or (
        state.get("kind") == "video"
    )
    media_label = "Media" if has_video else "Images"
    if state["active"]:
        mode = "video preview" if state.get("kind") == "video" else "image preview"
    else:
        mode = "text only"

    lines = [
        f"**Preview:** {_on_off(state['enabled'])}",
        f"**Mode:** {mode}",
        f"{sym.PANEL_HEADING} **{media_label}:** {count} / {limit}"
        + ("" if known else f" {sym.SEPARATOR} not listed yet"),
    ]
    active_item = next((item for item in items if item.get("active")), None)
    active_index = next(
        (index for index, item in enumerate(items, 1) if item.get("active")), 0
    )
    if active_index:
        kind = "video" if (active_item or {}).get("kind") == "video" else "image"
        lines.append(
            f"{sym.STATE_COMPLETED} **Selected:** {kind} {active_index}"
        )
    elif state["stored"]:
        lines.append(
            f"{sym.STATE_WARNING} **Selected:** the saved key is not in the gallery"
        )
    else:
        lines.append(f"{sym.SEPARATOR} **Selected:** none")

    warnings: list[str] = []
    if not state["storage"]:
        warnings.append(f"{sym.STATE_WARNING} {appearance_service.storage_help()}")
    if gallery is not None and gallery.get("error"):
        warnings.append(str(gallery["error"]))
    if gallery is not None and gallery.get("missing_selected"):
        warnings.append(
            f"{sym.STATE_WARNING} The selected item is missing from Storage. "
            "Select another item or delete that entry."
        )
    if state["enabled"] and not state["stored"]:
        warnings.append(
            f"{sym.STATE_WARNING} Preview is ON without a selected image or video, so the "
            "panels stay text-only."
        )
    if (
        state["stored"]
        and state.get("kind") == "image"
        and not state["public_base"]
    ):
        warnings.append(
            f"{sym.STATE_WARNING} PUBLIC_BASE_URL is not set, so Telegram cannot "
            "load an image preview."
        )
    if state.get("kind") == "video":
        failure_notice = appearance_service.video_delivery_failure_notice()
        if failure_notice and failure_notice not in notice:
            warnings.append(failure_notice)
    if warnings:
        lines.extend(["", *warnings])

    if known and items:
        lines.extend([
            "",
            f"`{sym.STATE_COMPLETED}` selects an item {sym.SEPARATOR} "
            f"`{sym.OP_DELETE}` deletes that item only.",
            "_Uploading keeps every image and video already stored._",
        ])
    elif known:
        lines.extend([
            "", "_No images or videos stored yet. Upload one to start the gallery._"
        ])
    if notice:
        lines.extend(["", notice])

    builder = InlinePanelBuilder()
    for index, item in enumerate(items, 1):
        mark = sym.STATE_COMPLETED if item.get("active") else sym.SELECT_EMPTY
        builder.add_buttons(
            (f"{mark} {index}", f"action:appearance_select:{item['token']}", PRIMARY),
            (sym.label(sym.OP_DELETE, str(index)),
             f"action:appearance_delete:{item['token']}", PRIMARY),
        )
    builder.add_row(
        sym.label(
            sym.OP_STOP if state["enabled"] else sym.OP_SAVE,
            "Disable preview" if state["enabled"] else "Enable preview",
        ),
        "action:appearance_toggle_preview",
        PRIMARY,
    )
    if state["stored"] and not active_index:
        builder.add_row(
            sym.label(sym.OP_DELETE, "Clear the selection"),
            "action:appearance_clear_selection",
            PRIMARY,
        )
    if not known or count < limit:
        builder.add_row(
            sym.label(
                sym.OP_CREATE if not count else sym.OP_SAVE,
                "Upload image" if not count else "Upload another image",
            ),
            f"input:{_PANEL}:image",
            PRIMARY,
        )
        builder.add_row(
            sym.label(
                sym.MEDIA_VIDEO,
                "Upload video" if not count else "Upload another video",
            ),
            f"input:{_PANEL}:video",
            PRIMARY,
        )
    else:
        lines.append(
            f"{sym.STATE_WARNING} The gallery is full ({limit}). Delete an item "
            "to upload another; nothing was removed automatically."
        )
    _nav(builder, f"panel:{_PANEL}")
    return "Preview Image & Video", "\n".join(lines), builder.build()


async def _preview_after(notice: str = "") -> tuple[str, str, list]:
    return _preview_view(await appearance_service.gallery(), notice=notice)


def _schedule_video_preparation() -> bool:
    """Start Telegram video delivery without blocking the panel response."""
    from backend.runtime.task_guard import guarded_create_task

    try:
        guarded_create_task(
            appearance_service.prepare_video_delivery(),
            name="lifeos-appearance-video-prepare",
        )
        return True
    except Exception as exc:  # noqa: BLE001 — scheduling failure is reported
        logger.warning(
            "[APPEARANCE] could not schedule video preparation: %s",
            type(exc).__name__,
        )
        return False


def _video_preparing_notice() -> str:
    return (
        f"{sym.STATE_WARNING} Telegram video delivery is being prepared in the "
        "background; panels stay text-only until it is ready."
    )


async def _preview_panel(event, extra: str) -> tuple[str, str, list] | None:
    return await _preview_after()


# ── Actions ──────────────────────────────────────────────────────────────────

async def _toggle_preview(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    enabled = settings_service.appearance_preview_enabled()
    if not settings_service.set_appearance_preview_enabled(not enabled):
        return _preview_view(
            notice=f"{sym.STATE_FAILED} Storage refused the change."
        )
    if settings_service.appearance_preview_enabled():
        notice = (
            f"{sym.OP_SAVE} Preview enabled. The selected item is reused "
            "when it is still stored."
        )
        if appearance_service.selected_media_kind() == "video":
            if _schedule_video_preparation():
                notice += " " + _video_preparing_notice()
            else:
                notice += " " + (
                    appearance_service.video_delivery_failure_notice()
                    or ""
                )
        return await _preview_after(notice=notice)
    return await _preview_after(
        notice=f"{sym.OP_STOP} Preview disabled; every stored image, video and "
        "the selection are kept."
    )


async def _select_image(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    _ok, notice = await appearance_service.select_image((extra or "").strip())
    if _ok and appearance_service.selected_media_kind() == "video":
        notice += " " + (
            _video_preparing_notice()
            if _schedule_video_preparation()
            else (appearance_service.video_delivery_failure_notice() or "")
        )
    return await _preview_after(notice=notice)


async def _delete_image(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    _ok, notice = await appearance_service.delete_image((extra or "").strip())
    return await _preview_after(notice=notice)


async def _clear_selection(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    _ok, notice = await appearance_service.clear_selection()
    return await _preview_after(notice=notice)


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


def _message_media(event) -> Any:
    message = getattr(event, "message", None)
    return getattr(message, "media", None) or getattr(event, "media", None)


def _declared_mime(event) -> str:
    """The MIME Telegram DECLARED, used only to corroborate the real content."""
    message = getattr(event, "message", None)
    if getattr(message, "photo", None) is not None:
        return "image/jpeg"
    document = getattr(message, "document", None)
    value = getattr(document, "mime_type", "") if document is not None else ""
    return str(value or "").strip().lower()


async def _download_bounded(
    event,
    *,
    limit: int | None = None,
    limit_mb: int | None = None,
    label: str = "image",
    label_mb: str = "appearance_download",
    prompt: str | None = None,
) -> tuple[bytes | None, str]:
    """Stream the owner's media with a hard byte cap on RECEIVED bytes.

    A reported Telegram size is never trusted: the transfer is stopped the
    moment the bytes actually received would exceed the ceiling, and nothing
    larger than the ceiling is ever buffered. No temporary file is created.
    """
    media = _message_media(event)
    if media is None:
        return None, (
            prompt or
            f"{sym.STATE_FAILED} Send a PNG, JPEG or WebP image as a photo or file."
        )
    client = getattr(event, "client", None)
    if client is None or not hasattr(client, "iter_download"):
        return None, f"{sym.STATE_FAILED} The {label} could not be read."

    limit = limit or appearance_service.MAX_IMAGE_BYTES
    limit_mb = limit_mb or appearance_service.MAX_IMAGE_MB
    buffer = bytearray()
    complete = False
    failed = 0
    stream = client.iter_download(media, chunk_size=_DOWNLOAD_CHUNK)
    try:
        async for chunk in stream:
            if not chunk:
                continue
            received = len(buffer) + len(chunk)
            if received > limit:
                failed = 1
                return None, (
                    f"{sym.STATE_FAILED} That file is larger than "
                    f"{limit_mb} MB. The upload was stopped "
                    "at the limit and nothing was stored."
                )
            buffer.extend(chunk)
        complete = True
    except asyncio.CancelledError:
        failed = 1
        raise
    except Exception as exc:  # noqa: BLE001 — a failed transfer is reported
        failed = 1
        logger.warning("[APPEARANCE] bounded media download failed: %s", exc)
        return None, f"{sym.STATE_FAILED} The {label} could not be downloaded."
    finally:
        close = getattr(stream, "aclose", None)
        if close is not None:
            try:
                await close()
            except Exception:  # noqa: BLE001 — closing a finished stream is harmless
                pass
        try:
            from backend.observability import egress_attribution as egress

            egress.record_telegram_download(
                buffer,
                label=label_mb,
                complete=complete,
                failed=failed,
            )
        except Exception:  # noqa: BLE001 — measurement never changes the transfer
            pass
    if not buffer:
        return None, f"{sym.STATE_FAILED} That file is empty."
    return bytes(buffer), ""


async def _image_input(
    text, chat_id, msg_id, inline_chat_id, inline_msg_id,
    extra: str = "", inline_id=None, event=None,
):
    """Take the owner's image from the EXISTING input listener.

    The transfer is bounded in memory, then validated and uploaded by the
    service without any transformation.
    """
    data, notice = await _download_bounded(event)
    if data is None:
        await _paint_input(inline_id, _preview_view(notice=notice))
        return
    try:
        _ok, notice = await appearance_service.install_image(
            data, _declared_mime(event)
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — a bad upload is reported, never fatal
        logger.warning("[APPEARANCE] image input failed: %s", exc)
        notice = f"{sym.STATE_FAILED} That upload could not be processed."
    await _paint_input(inline_id, await _preview_after(notice=notice))


async def _video_input(
    text, chat_id, msg_id, inline_chat_id, inline_msg_id,
    extra: str = "", inline_id=None, event=None,
):
    """Take the owner's video from the EXISTING input listener.

    The original bytes are streamed into a bounded buffer, validated by
    container header and uploaded untouched; no transcode or resize occurs.
    """
    data, notice = await _download_bounded(
        event,
        limit=appearance_service.MAX_VIDEO_BYTES,
        limit_mb=appearance_service.MAX_VIDEO_MB,
        label="video",
        label_mb="appearance_video_download",
        prompt=(
            f"{sym.STATE_FAILED} Send an MP4, MOV, WebM or MKV video as a file."
        ),
    )
    if data is None:
        await _paint_input(inline_id, _preview_view(notice=notice))
        return
    try:
        _ok, notice = await appearance_service.install_video(
            data, _declared_mime(event)
        )
        if _ok and appearance_service.selected_media_kind() == "video":
            notice += " " + (
                _video_preparing_notice()
                if _schedule_video_preparation()
                else (appearance_service.video_delivery_failure_notice() or "")
            )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — a bad upload is reported, never fatal
        logger.warning("[APPEARANCE] video input failed: %s", type(exc).__name__)
        notice = f"{sym.STATE_FAILED} That upload could not be processed."
    await _paint_input(inline_id, await _preview_after(notice=notice))


# ── Registration (no listener, no client, no loop) ───────────────────────────

def register(client, owner_id: int) -> None:
    register_panel(_PANEL, _home, parent="menu", title="Appearance")
    register_panel(_HEADER_PANEL, _header_panel, parent=_PANEL, title="Header Customization")
    register_panel(_PAGES_PANEL, _pages_panel, parent=_PANEL, title="Page Text")
    register_panel(_PAGE_PANEL, _page_panel, parent=_PAGES_PANEL, title="Page Text")
    register_panel(
        _PREVIEW_PANEL, _preview_panel, parent=_PANEL, title="Preview Image & Video"
    )

    register_action("appearance_toggle_preview", _toggle_preview)
    register_action("appearance_select", _select_image)
    register_action("appearance_delete", _delete_image)
    register_action("appearance_clear_selection", _clear_selection)
    register_action("appearance_reset_header", _reset_header)
    register_action("appearance_reset_page", _reset_page)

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
    register_input(_PANEL, "image", {
        "handler": _image_input,
        "prompt": (
            f"{sym.MEDIA_PHOTO} **Preview image**\n\nSend a PNG, JPEG or WebP image "
            f"(max {appearance_service.MAX_IMAGE_MB} MB, "
            f"{appearance_service.MAX_IMAGE_SIDE}px per side, up to "
            f"{appearance_service.MAX_IMAGE_PIXELS // 1_000_000} megapixels).\n\n"
            "_The original bytes are stored exactly as sent; up to "
            f"{appearance_service.MAX_GALLERY_IMAGES} images are kept._\n\n"
            "_Send it below._"
        ),
        "back": f"panel:{_PREVIEW_PANEL}",
    })
    register_input(_PANEL, "video", {
        "handler": _video_input,
        "prompt": (
            f"{sym.MEDIA_VIDEO} **Preview video**\n\nSend an MP4, MOV, WebM or "
            "MKV video as a file.\n\n"
            "_No duration, resolution or quality limit is applied and the original "
            "bytes are stored exactly as sent; no transcode or resize occurs. "
            f"The only byte ceiling is Telegram's upload limit "
            f"({appearance_service.MAX_VIDEO_MB} MB), and images and videos share "
            f"the {appearance_service.MAX_GALLERY_IMAGES}-item gallery._\n\n"
            "_Send it below._"
        ),
        "back": f"panel:{_PREVIEW_PANEL}",
    })
    logger.info("[APPEARANCE] panels registered for owner=%s", owner_id)
