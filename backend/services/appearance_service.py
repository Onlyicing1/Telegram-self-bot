"""Appearance personalization for the Glass UI.

Three independent areas, all stored on the EXISTING singleton settings row
(`settings_service` → `panel_settings_repository` → `panel_settings`):

* **global header** — a shared static title/description prepended to the
  customizable main pages;
* **per-main-page text** — title/body overrides for the pages reachable as
  top-level categories from the main menu;
* **preview media gallery** — an independent enable flag plus at most
  ``MAX_GALLERY_IMAGES`` original images and videos in one private Supabase
  Storage bucket, and the durable key of the ONE selected item. Images are
  delivered as inline photo results; MP4 videos (bounded to Telegram's 20 MB
  inline URL fetch limit) are delivered as inline video results whose content
  and thumbnail are public, versioned HTTPS documents served by this app.
  Telegram fetches the media itself, so no Telegram upload is performed and no
  chat or Saved Messages message is created anywhere.

Composition happens at the panel render boundary: ``panels._handle_panel``
for callback navigation and ``inline_engine._inline_router`` for the initial
inline result. Dynamic operational content (action results, confirmations,
paginated pickers) is never rewritten — only the home view of an eligible
main page is customizable.

Gallery inventory is the Storage bucket itself, under ONE prefix
(``appearance/preview/``): the objects ARE the gallery, so no table, no extra
column and no second settings system exists. The settings row only ever holds
the selected object's key — never image bytes, a signed/expiring URL, a
Telegram file/message id or a filename. The rendered preview is Telegram's
web-page preview of a public HTTPS page (``/appearance/preview/<version>``)
served by ``backend/web/app.py``, whose Open Graph tags point at
``/appearance/image/<version>`` and whose tap target is the existing Guide
site.

Uploads preserve the owner's original bytes exactly: no resize, no
recompression, no format conversion, no metadata stripping. Validation reads
the file's real content (Pillow for images, container headers for video)
inside a worker thread under hard size bounds, so a mislabelled, truncated or
decompression-bomb file is refused before it can be decoded without limit.
Videos are never transcoded, resized or degraded: the only video byte ceiling
is Telegram's 20 MB inline URL fetch limit.
"""
from __future__ import annotations

import asyncio
import base64
import html
import io
import logging
import os
import re
import struct
import time
import uuid
import zlib
from dataclasses import dataclass
from typing import Any

from backend.helper import symbols as sym
from backend.observability import egress_attribution as egress
from backend.services import settings_service

logger = logging.getLogger(__name__)

#: The main pages reachable as top-level categories from the main menu
#: (``misc._build_menu_buttons``). Sub-panels, inputs, pagination, pickers,
#: confirmation and result screens are deliberately absent: only these pages
#: are customizable. ``tests/test_appearance_ui.py`` asserts this tuple matches
#: the menu's own ``panel:*`` destinations, so the two can never drift.
MAIN_PAGE_IDS: tuple[str, ...] = (
    "menu",
    "save",
    "del",
    "profile",
    "db",
    "general",
    "settings",
    "cipher",
    "todo",
    "ai",
    "history",
    "appearance",
)

#: Canonical defaults, used for the Appearance UI and for deciding whether a
#: handler body is still its untouched default. An empty default body means the
#: page renders live content (counters, lists, provider/model state): a body
#: override is then shown ABOVE that live content instead of replacing it.
PAGE_DEFAULTS: dict[str, tuple[str, str]] = {
    "menu": ("LifeOS", "Choose a category:"),
    "save": (
        "Save",
        "Deep Save downloads the message and re-uploads it as a new Saved "
        "Messages message.",
    ),
    "del": ("Delete", "Choose a deletion scope:"),
    "profile": ("Profile", "Choose a section:"),
    "db": ("Database", "Choose an action:"),
    "general": ("General", ""),
    "settings": ("Settings", ""),
    "cipher": ("Cipher", "Private Communications\n\nChoose a section:"),
    "todo": ("Todo", ""),
    "ai": ("AI", ""),
    "history": ("History & Intelligence", ""),
    "appearance": ("Appearance", ""),
}

TITLE_LIMIT = 120
BODY_LIMIT = 800

# ── Image gallery bounds ─────────────────────────────────────────────────────
#
# These are the OWNER's quality contract as much as safety bounds: the original
# bytes are stored and served untouched up to 25 MiB (the bucket's own object
# ceiling), 8192 pixels per side and 50 decoded megapixels.
IMAGES_PREFIX = "appearance/preview"
MAX_GALLERY_IMAGES = 10
MAX_IMAGE_MB = 25
MAX_IMAGE_BYTES = 26_214_400
MAX_IMAGE_SIDE = 8192
MAX_IMAGE_PIXELS = 50_000_000

#: A full pixel decode proves an image is genuinely decodable, but its memory
#: cost grows with area. Above this budget the structural proof (container
#: trailer + Pillow's own header/CRC verification) is used instead, so a 50 MP
#: PNG is validated without materialising a 150 MB bitmap.
_DECODE_PIXEL_BUDGET = 12_000_000

#: One upload at a time inside this single-instance runtime: the count check and
#: the object write must not interleave, or two concurrent uploads could both
#: observe 9/10 and end at 11.
_UPLOAD_LOCK = asyncio.Lock()

_FORMAT_MIME = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
_MIME_EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
_IMAGE_EXT_MIME = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
_VIDEO_MIME_EXT = {
    "video/mp4": "mp4",
    "video/quicktime": "mov",
    "video/webm": "webm",
    "video/x-matroska": "mkv",
}
_VIDEO_EXT_MIME = {
    "mp4": "video/mp4",
    "mov": "video/quicktime",
    "webm": "video/webm",
    "mkv": "video/x-matroska",
}
_EXT_MIME = {**_IMAGE_EXT_MIME, **_VIDEO_EXT_MIME}
_MIME_EXT = {**_MIME_EXT, **_VIDEO_MIME_EXT}
_KEY_RE = re.compile(
    r"^appearance/preview/([0-9a-f]{32})\.(png|jpg|webp|mp4|mov|webm|mkv)$"
)
_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")

# ── Video bounds and delivery ────────────────────────────────────────────────
#
# Telegram fetches an inline video directly from its HTTP(S) URL and caps that
# fetch at 20 MB. The stored video is therefore bounded to the same limit; the
# original bytes are never transcoded or changed.
MAX_VIDEO_MB = 20
MAX_VIDEO_BYTES = MAX_VIDEO_MB * 1024 * 1024
_VIDEO_CACHE_BUDGET_BYTES = MAX_VIDEO_BYTES + (512 * 1024)
VIDEO_THUMB_SIDE = 320
_VIDEO_UPLOAD_TIMEOUT_S = 120.0
_FALLBACK_JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAoHBwgHBgoICAgLCgoLDhgQDg0NDh0VFhEYIx8lJCIf"
    "IiEmKzcvJik0KSEiMEExNDk7Pj4+JS5ESUM8SDc9Pjv/2wBDAQoLCw4NDhwQEBw7KCIoOzs7"
    "Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozs7Ozv/wAARCAACAAID"
    "ASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIE"
    "AwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRol"
    "JicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKT"
    "lJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx"
    "8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQD"
    "BAcFBAQAAQJ3AAECAxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcY"
    "GRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImK"
    "kpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq"
    "8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDyiiiitCT/2Q=="
)

#: Telegram's media-caption ceiling. A composed panel above it is delivered as
#: TEXT instead, so the owner's full text is never truncated.
MAX_CAPTION_CHARS = 1024

#: The inline-photo fetch limit Telegram applies to a web document. The image
#: is re-encoded for delivery only; the stored object is never touched.
TELEGRAM_PHOTO_MAX_BYTES = 5 * 1024 * 1024

#: Inline results carry a SEPARATE thumbnail document (``thumb``) as well as the
#: photo ``content``. Telegram rejects the whole answer with
#: ``PhotoThumbUrlEmptyError`` when that URL is absent, so the thumbnail is a
#: bounded JPEG rendition of the same selected object (never a second upload).
TELEGRAM_THUMB_MAX_SIDE = 320
TELEGRAM_THUMB_QUALITY = 80

#: How long a positive/negative readiness answer is reused before the gallery is
#: listed again. Panel renders are frequent; the gallery changes rarely.
_DELIVERY_READY_TTL = 30.0


class ImageRejected(Exception):
    """Uploaded media is not a supported, bounded, decodable image."""


class VideoRejected(Exception):
    """Uploaded media is not a supported, bounded video container."""


def _upload_failure_notice(exc: Exception) -> str:
    """Return a bounded, actionable message for a refused preview upload."""
    from backend.services import outbound_bandwidth_service as governor

    if isinstance(exc, governor.OutboundBandwidthHardLimitError):
        reason_code = getattr(exc, "reason_code", "")
        if reason_code in (
            governor.REFUSAL_MEASUREMENT_UNAVAILABLE,
            governor.REFUSAL_MEASUREMENT_UNTRUSTED,
            governor.REFUSAL_MEASUREMENT_PARTIAL,
        ):
            return (
                f"{sym.STATE_FAILED} Outbound bandwidth usage cannot be verified "
                "right now, so nothing was uploaded or changed. Try again later."
            )
        return (
            f"{sym.STATE_FAILED} The monthly outbound bandwidth limit is reached, "
            "so nothing was uploaded or changed. Try again after the monthly reset."
        )
    if isinstance(exc, governor.OutboundBandwidthExceededError):
        period = "daily" if getattr(exc, "period", "") == "daily" else "monthly"
        return (
            f"{sym.STATE_FAILED} The {period} outbound bandwidth limit is reached, "
            "so nothing was uploaded or changed. Try again later."
        )
    if isinstance(exc, governor.OutboundBandwidthUnavailableError):
        return (
            f"{sym.STATE_FAILED} Outbound bandwidth accounting is unavailable, "
            "so nothing was uploaded or changed. Try again later."
        )
    if isinstance(exc, governor.OutboundBandwidthPolicyError):
        return (
            f"{sym.STATE_FAILED} Outbound bandwidth protection refused the upload, "
            "so nothing was uploaded or changed. Try again later."
        )
    return f"{sym.STATE_FAILED} The upload failed, so nothing was changed."


# ── Page identity ────────────────────────────────────────────────────────────

def is_eligible(page_id: str) -> bool:
    return page_id in PAGE_DEFAULTS


def default_title(page_id: str) -> str:
    return PAGE_DEFAULTS.get(page_id, ("", ""))[0]


def default_body(page_id: str) -> str:
    return PAGE_DEFAULTS.get(page_id, ("", ""))[1]


def page_override(page_id: str) -> dict[str, str]:
    override = settings_service.appearance_page_overrides().get(page_id)
    return dict(override) if isinstance(override, dict) else {}


def page_state(page_id: str) -> dict[str, Any]:
    """Effective title/body plus what is customized, for the Appearance UI."""
    override = page_override(page_id)
    return {
        "page_id": page_id,
        "title": override.get("title") or default_title(page_id),
        "body": override.get("body") or default_body(page_id),
        "default_title": default_title(page_id),
        "default_body": default_body(page_id),
        "custom_title": bool(override.get("title")),
        "custom_body": bool(override.get("body")),
    }


def customized_page_count() -> int:
    overrides = settings_service.appearance_page_overrides()
    return sum(1 for page_id in MAIN_PAGE_IDS if overrides.get(page_id))


# ── Writes (validated; never store an invalid value) ─────────────────────────

def set_header(field: str, value: str) -> tuple[bool, str]:
    """Persist one global header field. ``field`` is ``title`` or ``body``."""
    text = _clean_text(value, single_line=(field == "title"))
    limit = TITLE_LIMIT if field == "title" else BODY_LIMIT
    if not text:
        return False, f"{sym.STATE_FAILED} That value is empty, so nothing was changed."
    if len(text) > limit:
        return False, (
            f"{sym.STATE_FAILED} Too long: {len(text)} characters (limit {limit}). "
            "Nothing was changed."
        )
    if field == "title":
        ok = settings_service.set_appearance_header_title(text)
    elif field == "body":
        ok = settings_service.set_appearance_header_body(text)
    else:
        return False, f"{sym.STATE_FAILED} Unknown header field."
    if not ok:
        return False, f"{sym.STATE_FAILED} Storage refused the change; nothing was saved."
    return True, f"{sym.OP_SAVE} Header {field} saved."


def reset_header(field: str) -> tuple[bool, str]:
    """Clear one header field (``title``/``body``) or ``both``."""
    if field == "title":
        ok = settings_service.set_appearance_header_title("")
        label = "title"
    elif field == "body":
        ok = settings_service.set_appearance_header_body("")
        label = "description"
    elif field == "both":
        ok = (
            settings_service.set_appearance_header_title("")
            and settings_service.set_appearance_header_body("")
        )
        label = "title and description"
    else:
        return False, f"{sym.STATE_FAILED} Unknown header field."
    if not ok:
        return False, f"{sym.STATE_FAILED} Storage refused the reset; nothing was changed."
    return True, f"{sym.OP_REFRESH} Header {label} reset to the default."


def set_page_text(page_id: str, field: str, value: str) -> tuple[bool, str]:
    """Persist one field of one eligible main page's override."""
    if not is_eligible(page_id):
        return False, f"{sym.STATE_FAILED} {page_id!r} is not a customizable main page."
    if field not in ("title", "body"):
        return False, f"{sym.STATE_FAILED} Unknown page field."
    text = _clean_text(value, single_line=(field == "title"))
    limit = TITLE_LIMIT if field == "title" else BODY_LIMIT
    if not text:
        return False, f"{sym.STATE_FAILED} That value is empty, so nothing was changed."
    if len(text) > limit:
        return False, (
            f"{sym.STATE_FAILED} Too long: {len(text)} characters (limit {limit}). "
            "Nothing was changed."
        )
    overrides = settings_service.appearance_page_overrides()
    overrides.setdefault(page_id, {})[field] = text
    if not settings_service.set_appearance_page_overrides(overrides):
        return False, f"{sym.STATE_FAILED} Storage refused the change; nothing was saved."
    return True, f"{sym.OP_SAVE} {default_title(page_id)} {field} saved."


def reset_page_text(page_id: str, field: str) -> tuple[bool, str]:
    """Clear one field (``title``/``body``) or ``all`` of one page's override."""
    if not is_eligible(page_id):
        return False, f"{sym.STATE_FAILED} {page_id!r} is not a customizable main page."
    overrides = settings_service.appearance_page_overrides()
    fields = overrides.get(page_id) or {}
    if field == "all":
        overrides.pop(page_id, None)
        label = "customization"
    elif field in ("title", "body"):
        fields.pop(field, None)
        if fields:
            overrides[page_id] = fields
        else:
            overrides.pop(page_id, None)
        label = field
    else:
        return False, f"{sym.STATE_FAILED} Unknown page field."
    if not settings_service.set_appearance_page_overrides(overrides):
        return False, f"{sym.STATE_FAILED} Storage refused the reset; nothing was changed."
    return True, f"{sym.OP_REFRESH} {default_title(page_id)} {label} reset to the default."


def _clean_text(value: str, *, single_line: bool) -> str:
    text = (value or "").replace("\x00", "")
    if single_line:
        return " ".join(text.split())
    return text.replace("\r\n", "\n").strip()


# ── Composition ──────────────────────────────────────────────────────────────

def compose_text(panel_id: str, extra: str, title: str, body: str) -> tuple[str, str]:
    """Apply the global header and the page override to one rendered view.

    Only the home view (``extra == ""``) of an eligible main page is touched,
    so a confirmation, picker, paginated list or dynamic result rendered under
    the same panel keeps its own text.

    The three composition sources (global header, per-page override, the
    handler's own body) are joined as DISTINCT fragments: identical text
    configured in more than one place is rendered once, and order is preserved
    (page title, header description, page override, live handler body). Text
    WITHIN the handler's own body is never deduplicated — only whole fragments
    supplied by different layers are compared.
    """
    if not is_eligible(panel_id) or extra:
        return title, body

    override = page_override(panel_id)
    page_title = override.get("title") or title

    page_fragments: list[str] = []
    custom_body = override.get("body")
    if custom_body:
        page_fragments.append(custom_body)
        canonical = default_body(panel_id)
        if body and not (canonical and body.strip() == canonical.strip()):
            page_fragments.append(body)
    elif body:
        page_fragments.append(body)

    header_title = settings_service.appearance_header_title().strip()
    header_body = settings_service.appearance_header_body().strip()

    if header_title:
        parts: list[str] = []
        if page_title and page_title.strip() != header_title:
            parts.append(f"**{page_title}**")
        parts.extend(_distinct_fragments([header_body, *page_fragments]))
        return header_title, "\n\n".join(parts)

    return page_title, "\n\n".join(
        _distinct_fragments([header_body, *page_fragments])
    )


def _distinct_fragments(fragments: list[str]) -> list[str]:
    """Join one view's composition fragments, each non-empty text exactly once.

    Comparison is on the whole stripped fragment, so a header line that merely
    occurs inside a longer live body is not removed — only the same fragment
    arriving from two composition layers is collapsed.
    """
    seen: set[str] = set()
    distinct: list[str] = []
    for fragment in fragments:
        text = (fragment or "").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        distinct.append(text)
    return distinct


def video_attachment_notice(version: str | None = None) -> str:
    """Bounded, user-facing error when a selected video could not be attached.

    The HTTP path never uploads to Telegram. A failure is reported explicitly
    only when preparation actually failed; a missing cache before preparation
    is not an error. It never exposes exception text, ids or credentials.
    """
    target = version or preview_version()
    key = settings_service.appearance_preview_image_key()
    if (
        not target
        or not key
        or not settings_service.appearance_preview_enabled()
        or selected_media_kind() != "video"
    ):
        return ""
    if _video_cache_valid(target, key) and not _VIDEO_ERRORS.get(target):
        return ""
    reason = _VIDEO_ERRORS.get(target)
    if not reason:
        return ""
    return (
        f"{sym.STATE_WARNING} Video preview is not attached: {reason} "
        "Open Appearance → Preview Image & Video and select the video again to retry."
    )


def preview_requested(panel_id: str, extra: str = "") -> bool:
    """Whether this main-page home view requests the selected video."""
    return bool(
        is_eligible(panel_id)
        and not extra
        and settings_service.appearance_preview_enabled()
        and selected_media_kind() == "video"
        and token_from_key(settings_service.appearance_preview_image_key())
    )


def with_preview(panel_id: str, extra: str, title: str, body: str) -> tuple[str, str]:
    """Compose the view's TEXT only; the image/video travels as panel media.

    No URL is ever composed into the text: an image is the inline result's
    PHOTO, and a video is its HTTP inline VIDEO. An enabled video whose
    preparation explicitly failed carries one clear, bounded error line.
    """
    composed_title, composed_body = compose_text(panel_id, extra, title, body)
    if (
        is_eligible(panel_id)
        and not extra
        and selected_media_kind() == "video"
        and settings_service.appearance_preview_enabled()
    ):
        notice = video_attachment_notice()
        if notice:
            composed_body = (
                f"{composed_body}\n\n{notice}" if composed_body else notice
            )
    return composed_title, composed_body


def _apply_failure_notice(result, composed: str, reason: str) -> None:
    reason = (reason or "the selected video could not be prepared").strip()
    if len(reason) > 240:
        reason = reason[:237] + "..."
    message = getattr(result, "send_message", None)
    if message is None:
        return
    message.message = (
        f"{composed}\n\n{sym.STATE_FAILED} **Video preview failed:** {reason}"
    )
    if hasattr(message, "no_webpage"):
        message.no_webpage = True


async def apply_to_inline_results(
    panel_id: str,
    extra: str,
    results: list,
    *,
    failure_reason: str = "",
) -> list:
    """Apply the appearance layer to freshly built inline results.

    Images are rebuilt as URL-backed PHOTO results (the existing image feature).
    Videos are rebuilt as URL-backed VIDEO results only after the selected MP4
    and its thumbnail have been prepared once in bounded RAM from Storage; the
    same caption and inline keyboard ride on that Helper-owned message.
    Failure degrades to an explicit text failure panel, never a stale video.
    """
    if not is_eligible(panel_id) or extra or not results:
        return results

    version = preview_version()
    kind = selected_media_kind()
    preview_on = preview_active()
    image_ready: bool | None = None
    video_mode = bool(
        settings_service.appearance_preview_enabled()
        and version
        and kind == "video"
    )
    video_delivery = None
    video_failure = ""
    if video_mode:
        if failure_reason:
            video_failure = str(failure_reason)
        else:
            marker = _video_selection_state()
            ok = await prepare_video_delivery(version)
            if _video_selection_state() != marker:
                ok = False
                video_failure = "the selection changed while preparing the video"
                _set_video_error(version, video_failure)
            elif ok:
                video_delivery = _video_delivery_from_cache(version)
                if video_delivery is None:
                    ok = False
                    video_failure = _VIDEO_ERRORS.get(version) or "the selected video could not be prepared"
            else:
                video_failure = _VIDEO_ERRORS.get(version) or "the selected video could not be prepared"
            if not ok:
                logger.info(
                    "[APPEARANCE] video result unavailable for panel='%s' "
                    "version=%s — answering with explicit failure text",
                    panel_id, version,
                )
    built_state: tuple[str, str] = ("text", "")
    composed_any = False
    output: list = []
    for result in results:
        message = getattr(result, "send_message", None)
        text = getattr(message, "message", None)
        if not isinstance(text, str):
            output.append(result)
            continue
        split = _split_rendered_text(text, panel_id)
        if split is None:
            output.append(result)
            continue
        title, body = compose_text(panel_id, extra, *split)
        composed = _compose_rendered(title, body)
        composed_any = True
        if video_mode:
            if video_delivery is None:
                _apply_failure_notice(result, composed, video_failure)
                output.append(result)
                continue
            caption = caption_for(composed)
            if not caption:
                _apply_failure_notice(
                    result, composed,
                    f"the caption needs {len(composed)} characters (limit {MAX_CAPTION_CHARS})",
                )
                output.append(result)
                continue
            output.append(_as_video_result(result, caption, video_delivery))
            built_state = ("video", version)
            continue
        caption = caption_for(composed)
        if preview_on and caption and version and kind == "image":
            if image_ready is None:
                image_ready = await delivery_ready()
            if image_ready:
                photo_url = telegram_photo_url()
                thumb_url = telegram_thumb_url()
                if photo_url and thumb_url:
                    output.append(
                        _as_photo_result(result, caption, photo_url, thumb_url)
                    )
                    built_state = ("media", version)
                    continue
        message.message = composed
        if hasattr(message, "no_webpage"):
            message.no_webpage = True
        output.append(result)

    # Only claim a state when a result was genuinely composed; a result whose
    # text could not be recognised is left alone rather than mislabelled.
    if composed_any:
        note_built(panel_id, built_state)
    return output


def _as_video_result(result, caption: str, delivery):
    """One Helper-owned URL-backed HTTP inline VIDEO result.

    Telegram's raw TL shape for a URL-backed inline video is
    ``InputBotInlineResult(type="video")`` with an ``InputWebDocument`` content
    carrying ``DocumentAttributeVideo`` and a SEPARATE JPEG ``thumb`` document;
    ``InputBotInlineMessageMediaAuto`` carries the caption and keyboard so all of
    them belong to the same via-bot message.

    Both web documents declare ``size=0`` (unknown), like Telegram's own Bot API
    server (TDLib) and the existing photo result. Telegram validates the
    declared size at ``messages.setInlineBotResults`` time and refuses an
    oversized declaration with ``WEBDOCUMENT_SIZE_TOO_BIG`` before fetching the
    URL; the real byte length is enforced by the HTTP route and Telegram's URL
    fetch limit instead.
    """
    from telethon.tl import types

    message = getattr(result, "send_message", None)
    markup = getattr(message, "reply_markup", None)
    return types.InputBotInlineResult(
        id=str(getattr(result, "id", "0") or "0"),
        type="video",
        title=str(getattr(result, "title", "") or "LifeOS")[:255],
        content=types.InputWebDocument(
            url=delivery.video_url,
            size=0,
            mime_type="video/mp4",
            attributes=[
                types.DocumentAttributeVideo(
                    duration=float(delivery.duration or 0.0),
                    w=int(delivery.width or 0),
                    h=int(delivery.height or 0),
                    supports_streaming=True,
                )
            ],
        ),
        thumb=types.InputWebDocument(
            url=delivery.thumb_url,
            size=0,
            mime_type="image/jpeg",
            attributes=[],
        ),
        send_message=types.InputBotInlineMessageMediaAuto(
            message=caption,
            reply_markup=markup,
        ),
    )


def _as_photo_result(result, caption: str, image_url: str, thumb_url: str):
    """Rebuild one inline result as a PHOTO result carrying ``caption``.

    ``InputBotInlineResult`` with ``type="photo"``, an ``InputWebDocument``
    content AND a separate ``InputWebDocument`` thumbnail is Telegram's own
    shape for an inline photo (the Bot API's ``InlineQueryResultPhoto``, whose
    ``thumb_url`` is required). The raw TL constructor carries the thumbnail in
    its OWN ``thumb`` field (``flags.4``); putting the document only in
    ``content`` left ``thumb`` absent and Telegram answered the whole query with
    ``PhotoThumbUrlEmptyError``. Both documents point at the existing versioned
    image route, as JPEG renditions of the same stored object.

    The existing inline keyboard is carried over untouched, so navigation is
    unchanged, and neither URL is ever part of the caption or any message text.
    """
    from telethon.tl import types

    message = getattr(result, "send_message", None)
    markup = getattr(message, "reply_markup", None)
    return types.InputBotInlineResult(
        id=str(getattr(result, "id", "0") or "0"),
        type="photo",
        title=str(getattr(result, "title", "") or "LifeOS")[:255],
        content=types.InputWebDocument(
            url=image_url,
            size=0,
            mime_type="image/jpeg",
            attributes=[],
        ),
        thumb=types.InputWebDocument(
            url=thumb_url,
            size=0,
            mime_type="image/jpeg",
            attributes=[],
        ),
        send_message=types.InputBotInlineMessageMediaAuto(
            message=caption,
            reply_markup=markup,
        ),
    )


def contains_photo_result(results: list) -> bool:
    """Whether an answer actually attempts Appearance photo delivery."""
    return any(getattr(result, "type", "") == "photo" for result in results or [])


def contains_video_result(results: list) -> bool:
    """Whether an answer actually attempts Appearance video delivery."""
    return any(getattr(result, "type", "") == "video" for result in results or [])


def contains_media_result(results: list) -> bool:
    """Whether an answer attempts either Appearance media delivery method."""
    return any(
        getattr(result, "type", "") in ("photo", "video")
        for result in results or []
    )


def _split_rendered_text(text: str, panel_id: str) -> tuple[str, str] | None:
    from backend.helper.panel_registry import get_panel_title
    from backend.helper.panel_render import _style

    for candidate in (get_panel_title(panel_id), default_title(panel_id)):
        if not candidate:
            continue
        prefix = f"**{_style(candidate)}**"
        if text.startswith(prefix):
            return candidate, text[len(prefix):].lstrip("\n")
    return None


def _compose_rendered(title: str, body: str) -> str:
    from backend.helper.panel_render import _style

    if title and body:
        return f"**{_style(title)}**\n\n{_style(body)}"
    if title:
        return f"**{_style(title)}**"
    return _style(body) or ""


# ── Preview identity ─────────────────────────────────────────────────────────

def public_base_url() -> str:
    """The public HTTPS origin used in preview URLs ("" when unconfigured)."""
    for name in ("PUBLIC_BASE_URL", "RENDER_EXTERNAL_URL"):
        value = (os.getenv(name) or "").strip().rstrip("/")
        if value:
            if value.startswith("https://"):
                return value
            logger.warning("appearance: %s is not an https:// URL — preview disabled", name)
            return ""
    return ""


def token_from_key(key: str) -> str:
    """The short identifier/version of one gallery object key ("" if invalid)."""
    match = _KEY_RE.match(str(key or ""))
    return match.group(1) if match else ""


def preview_version() -> str:
    return token_from_key(settings_service.appearance_preview_image_key())


def preview_url() -> str:
    base = public_base_url()
    version = preview_version()
    if not base or not version:
        return ""
    return f"{base}/appearance/preview/{version}"


def preview_image_url() -> str:
    base = public_base_url()
    version = preview_version()
    if not base or not version:
        return ""
    return f"{base}/appearance/image/{version}"


def media_kind_for_key(key: str) -> str:
    """``"image"``, ``"video"`` or ``""`` for one stored gallery key."""
    match = _KEY_RE.match(str(key or ""))
    if not match:
        return ""
    extension = match.group(2).lower()
    if extension in _VIDEO_EXT_MIME:
        return "video"
    if extension in _IMAGE_EXT_MIME:
        return "image"
    return ""


def selected_media_kind() -> str:
    """The kind of the currently selected gallery key (``""`` when none)."""
    return media_kind_for_key(settings_service.appearance_preview_image_key())


def preview_active() -> bool:
    """True only when a genuine preview can be rendered right now.

    Both images and videos are fetched by Telegram from the public HTTPS origin;
    a video is additionally bounded to the inline fetch ceiling.
    """
    if not settings_service.appearance_preview_enabled():
        return False
    kind = selected_media_kind()
    return bool(kind) and bool(public_base_url())


#: Monotonic selection generation so an async preparation can detect a changed
#: selection before composing an inline result from stale bytes.
_SELECTION_GENERATION = 0
_RESTORED_KEY = ""


def _video_selection_state() -> tuple[str, int]:
    return settings_service.appearance_preview_image_key(), _SELECTION_GENERATION


def _selection_changed() -> None:
    global _SELECTION_GENERATION
    forget_video_cache()
    _VIDEO_ERRORS.clear()
    _VIDEO_FAILED.clear()
    _SELECTION_GENERATION += 1


def restore_video_selection_at_startup() -> str:
    """Restore the persisted selection once into process RAM at startup.

    Called right after settings_service.load_all(); it reads the already-loaded
    settings cache only (no extra DB read) and clears any process-local media
    state from an earlier selection.
    """
    global _RESTORED_KEY, _SELECTION_GENERATION
    forget_video_cache()
    _VIDEO_ERRORS.clear()
    _VIDEO_FAILED.clear()
    key = settings_service.appearance_preview_image_key()
    _RESTORED_KEY = key if media_kind_for_key(key) == "video" else ""
    _SELECTION_GENERATION += 1
    logger.info(
        "[APPEARANCE] selection restored to RAM: stored=%s kind=%s",
        bool(key), media_kind_for_key(key),
    )
    return _RESTORED_KEY


def preview_status() -> dict[str, Any]:
    """The selected-media view; the gallery itself is read by :func:`gallery`."""
    enabled = settings_service.appearance_preview_enabled()
    key = settings_service.appearance_preview_image_key()
    kind = media_kind_for_key(key)
    return {
        "enabled": enabled,
        "stored": bool(key),
        "selected": token_from_key(key),
        "kind": kind,
        "active": preview_active(),
        "public_base": bool(public_base_url()),
        "storage": storage_available(),
        "mode": kind if preview_active() and kind else "text",
        "video_error": (
            video_attachment_notice() if enabled and kind == "video" else ""
        ),
        "max_images": MAX_GALLERY_IMAGES,
    }


# ── Telegram media delivery ──────────────────────────────────────────────────
#
# The preview reaches Telegram as the panel message's PHOTO, with the panel's
# own text as its caption. There are exactly two delivery states, and a panel
# message can only be ONE of them:
#
#   ("media", <version>) — a photo message built from the selected object
#   ("text", "")        — a text message with web-page previews suppressed
#
# Telegram cannot turn a photo message back into a text one, and cannot swap a
# photo without an upload, so any change of state is delivered by REPLACING the
# panel message through the existing lifecycle (create first, delete the old
# one after) rather than by editing it in place.

#: ``(mode, version)`` last known to be on screen, per panel message.
_DELIVERED: dict[tuple[int, int], tuple[str, str]] = {}

#: State the inline builder actually produced, per panel id. The builder runs in
#: the Helper Bot's inline query; ``lifecycle.create_panel`` claims it once the
#: message exists, so a fresh panel is recorded as what it really is.
_BUILT: dict[str, tuple[str, str]] = {}

_READY_AT: float = 0.0
_READY_VALUE: bool = False
#: The last readiness probe FAILED (no verdict) instead of answering "no".
_READY_ERROR: bool = False


def caption_for(text: str) -> str:
    """The media caption for a composed panel text ("" when it cannot be one)."""
    text = text or ""
    if not text.strip() or len(text) > MAX_CAPTION_CHARS:
        return ""
    return text


def telegram_photo_url() -> str:
    """The public JPEG rendition of the selected image ("" when unavailable)."""
    base = public_base_url()
    version = preview_version()
    if not base or not version:
        return ""
    return f"{base}/appearance/image/{version}?fmt=jpeg"


def telegram_thumb_url() -> str:
    """The public JPEG THUMBNAIL rendition of the selected image ("" if none).

    This is the ``thumb`` web document the inline photo result must carry; it is
    a bounded rendition served by the same existing image route, never a second
    storage object and never part of any message text.
    """
    base = public_base_url()
    version = preview_version()
    if not base or not version:
        return ""
    return f"{base}/appearance/image/{version}?fmt=jpeg&thumb=1"


def telegram_video_url(version: str = "") -> str:
    """The public, versioned MP4 URL Telegram fetches for the selected video."""
    base = public_base_url()
    target = version or preview_version()
    if not base or not target:
        return ""
    return f"{base}/appearance/video/{target}/file.mp4"


def telegram_video_thumb_url(version: str = "") -> str:
    """The required JPEG poster URL for the HTML inline video result."""
    base = public_base_url()
    target = version or preview_version()
    if not base or not target:
        return ""
    return f"{base}/appearance/video/{target}/thumb.jpg"


async def delivery_ready(force: bool = False) -> bool:
    """Whether the SELECTED object genuinely exists and can be delivered.

    Images are checked against a cached Storage listing. A video is deliverable
    only when its prepared, persisted Helper Bot reference matches the current
    selection; this is a memory-only check and never touches Storage or
    Telegram in the inline-query path.
    """
    global _READY_AT, _READY_VALUE, _READY_ERROR
    now = time.monotonic()
    if preview_active() and selected_media_kind() == "video":
        key = settings_service.appearance_preview_image_key()
        version = preview_version()
        ready = bool(
            version
            and key
            and _video_cache_valid(version, key)
            and not _VIDEO_ERRORS.get(version)
        )
        _READY_AT = now
        _READY_VALUE = ready
        _READY_ERROR = False
        return ready
    if not force and _READY_AT and (now - _READY_AT) < _DELIVERY_READY_TTL:
        return _READY_VALUE

    ready = False
    error = False
    if preview_active() and storage_available():
        key = settings_service.appearance_preview_image_key()
        try:
            entries = await asyncio.to_thread(_list_sync)
            ready = any(entry["key"] == key for entry in entries)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — an unreadable gallery is not media
            logger.warning("appearance: delivery readiness check failed: %s", exc)
            ready = False
            error = True
    _READY_AT = now
    _READY_VALUE = ready
    _READY_ERROR = error
    return ready


def delivery_unknown() -> bool:
    """Whether the last readiness probe FAILED — no verdict, not "unavailable".

    A transiently unreadable gallery must never be read as "this panel should
    be text": nothing changes on an unknown answer.
    """
    return _READY_ERROR


def note_built(panel_id: str, state: tuple[str, str]) -> None:
    """Record what the inline builder produced for this panel query."""
    _BUILT[str(panel_id)] = state


def claim_built(panel_id: str) -> tuple[str, str] | None:
    """Take (and clear) the state the inline builder produced for ``panel_id``."""
    return _BUILT.pop(str(panel_id), None)


def note_delivered(chat_id: int, msg_id: int, state: tuple[str, str]) -> None:
    """Record the state that is actually on screen for one panel message."""
    key = (int(chat_id or 0), int(msg_id or 0))
    if not key[0] or not key[1]:
        return
    _DELIVERED[key] = state
    if len(_DELIVERED) > 256:  # bounded: the oldest panel is dropped
        _DELIVERED.pop(next(iter(_DELIVERED)))


def forget_delivered(chat_id: int, msg_id: int) -> None:
    _DELIVERED.pop((int(chat_id or 0), int(msg_id or 0)), None)


def delivered_state(chat_id: int, msg_id: int) -> tuple[str, str] | None:
    return _DELIVERED.get((int(chat_id or 0), int(msg_id or 0)))


def fits_as_caption(title: str = "", body: str = "") -> bool:
    """Whether this composed MAIN-PAGE view can be delivered as a caption.

    Telegram caps a media caption; a view above that limit cannot be shown on a
    photo message at all. That is a genuine delivery limitation of the message
    (the view is delivered as text in full), not a change of content identity.
    """
    return bool(caption_for(_compose_rendered(title, body)))


def desired_state(*, caption_fits: bool = True) -> tuple[str, str]:
    """The delivery state the CURRENT settings should put on screen.

    Deliberately independent of ordinary panel CONTENT: whether a save result,
    a model-test progress line or a status message changed never changes the
    state a panel message is supposed to have. ``caption_fits`` is a capability
    of the view (can a photo message carry this text at all), not a text diff.
    """
    version = preview_version()
    kind = selected_media_kind()
    if caption_fits and preview_active() and version:
        if kind == "video":
            key = settings_service.appearance_preview_image_key()
            if _video_cache_valid(version, key) and not _VIDEO_ERRORS.get(version):
                return ("video", version)
        elif kind == "image" and _READY_VALUE:
            return ("media", version)
    return ("text", "")


def needs_new_message(
    chat_id: int, msg_id: int, *, caption_fits: bool = True
) -> bool:
    """Whether this panel message must be REPLACED to match the desired state.

    Telegram cannot remove media from a message or exchange it without an
    upload, so a text↔media switch, or a different selected image, needs a new
    message. An unknown state (fresh process, panel created by an older build)
    is replaced once when media is what should be shown.
    """
    desired = desired_state(caption_fits=caption_fits)
    delivered = delivered_state(chat_id, msg_id)
    if delivered is None:
        return desired[0] in ("media", "video")
    return delivered != desired


def reset_delivery_state() -> None:
    """Forget every recorded state (process start, and isolated tests)."""
    global _READY_AT, _READY_VALUE, _READY_ERROR, _SELECTION_GENERATION
    _DELIVERED.clear()
    _BUILT.clear()
    _READY_AT = 0.0
    _READY_VALUE = False
    _READY_ERROR = False
    _VIDEO_FAILED.clear()
    _VIDEO_ERRORS.clear()
    _SELECTION_GENERATION += 1
    forget_video_cache()
    forget_image_cache()
    reset_appearance_http_diagnostics()


def preview_meta(version: str) -> dict[str, str] | None:
    """Open Graph metadata for the SELECTED preview version, or ``None``."""
    current = preview_version()
    base = public_base_url()
    if (
        not version
        or not current
        or version != current
        or not base
        or selected_media_kind() != "image"
    ):
        return None
    title = settings_service.appearance_header_title().strip() or "LifeOS"
    description = (
        settings_service.appearance_header_body().strip()
        or "LifeOS — Glass UI panel for your own Telegram account."
    )
    return {
        "version": version,
        "title": title,
        "description": description,
        "image_url": f"{base}/appearance/image/{version}",
        "url": f"{base}/guide/",
    }


def preview_html(meta: dict[str, str]) -> str:
    """The public page Telegram reads for its preview (and opens on tap).

    It carries the Open Graph tags and immediately continues to the existing
    Guide site; it is not a second application UI.
    """
    title = html.escape(meta["title"])
    description = html.escape(meta["description"])
    image = html.escape(meta["image_url"])
    url = html.escape(meta["url"])
    return (
        "<!doctype html>\n"
        '<html lang="en" dir="ltr">\n<head>\n<meta charset="utf-8" />\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1.0" />\n'
        f"<title>{title}</title>\n"
        f'<meta name="description" content="{description}" />\n'
        '<meta property="og:type" content="website" />\n'
        f'<meta property="og:title" content="{title}" />\n'
        f'<meta property="og:description" content="{description}" />\n'
        f'<meta property="og:image" content="{image}" />\n'
        '<meta property="og:image:type" content="image/*" />\n'
        f'<meta property="og:url" content="{url}" />\n'
        '<meta name="twitter:card" content="summary_large_image" />\n'
        f'<meta name="twitter:image" content="{image}" />\n'
        f'<link rel="canonical" href="{url}" />\n'
        f'<meta http-equiv="refresh" content="0; url={url}" />\n'
        "</head>\n<body>\n"
        f'<p><a href="{url}">{title}</a></p>\n'
        f'<img src="{image}" alt="" />\n'
        f"<script>location.replace({meta['url']!r});</script>\n"
        "</body>\n</html>\n"
    )


# ── Durable image storage (Supabase Storage; never the local filesystem) ─────

def bucket() -> str:
    """The Appearance bucket: the dedicated one only, never the archive bucket."""
    return (os.getenv("APPEARANCE_MEDIA_BUCKET") or "").strip()


def storage_available() -> bool:
    from backend.db import client as db_client

    return bool(bucket()) and db_client.get_db() is not None


def storage_help() -> str:
    return (
        "Durable image storage is not configured. Set APPEARANCE_MEDIA_BUCKET to "
        "the private Appearance Storage bucket and keep SUPABASE_URL / "
        "SUPABASE_SERVICE_ROLE_KEY set."
    )


# ── Content validation (real bytes, bounded, off the event loop) ─────────────

def sniff_image(data: bytes) -> tuple[str, int, int] | None:
    """Return ``(mime, width, height)`` from the bytes themselves.

    A cheap header probe used for the image response's content type; it never
    decides whether an upload is accepted (``validate_image`` does, by
    decoding).
    """
    if not data:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        if len(data) < 33 or data[12:16] != b"IHDR":
            return None
        width = int.from_bytes(data[16:20], "big")
        height = int.from_bytes(data[20:24], "big")
        return ("image/png", width, height) if width and height else None
    if data.startswith(b"\xff\xd8"):
        size = _jpeg_size(data)
        return ("image/jpeg", *size) if size else None
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        size = _webp_size(data)
        return ("image/webp", *size) if size else None
    return None


def validate_image(data: bytes, declared_mime: str = "") -> tuple[str, int, int]:
    """Validate real content, bounds and decodability; raise :class:`ImageRejected`.

    Runs synchronously (callers offload it with ``asyncio.to_thread``) so no
    decoding ever happens on the event loop. The bytes are never modified: this
    function only reads them.
    """
    if not data:
        raise ImageRejected("the file is empty")
    if len(data) > MAX_IMAGE_BYTES:
        raise ImageRejected(
            f"the image is larger than {MAX_IMAGE_MB} MB "
            f"({len(data)} bytes received, limit {MAX_IMAGE_BYTES})"
        )
    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError as exc:  # pragma: no cover - pinned dependency
        raise ImageRejected("image validation is unavailable on this server") from exc

    declared = (declared_mime or "").strip().lower()
    if declared.split(";")[0] == "image/jpg":
        declared = "image/jpeg"

    try:
        with Image.open(io.BytesIO(data)) as image:
            fmt = (image.format or "").upper()
            mime = _FORMAT_MIME.get(fmt)
            if mime is None:
                raise ImageRejected("that file is not a PNG, JPEG or WebP image")
            width, height = image.size
            if width < 1 or height < 1:
                raise ImageRejected("the image has no usable dimensions")
            if width > MAX_IMAGE_SIDE or height > MAX_IMAGE_SIDE:
                raise ImageRejected(
                    f"the image is {width}x{height}; the limit is "
                    f"{MAX_IMAGE_SIDE}px per side"
                )
            if width * height > MAX_IMAGE_PIXELS:
                raise ImageRejected(
                    f"the image is {width}x{height} "
                    f"({width * height / 1_000_000:.1f} megapixels); the limit is "
                    f"{MAX_IMAGE_PIXELS // 1_000_000} megapixels"
                )
            image.verify()
    except ImageRejected:
        raise
    except UnidentifiedImageError as exc:
        raise ImageRejected("that file is not a readable PNG, JPEG or WebP image") from exc
    except Image.DecompressionBombError as exc:
        raise ImageRejected("the image is too large to be decoded safely") from exc
    except (OSError, ValueError, SyntaxError, IndexError) as exc:
        raise ImageRejected("that image file is damaged or truncated") from exc

    if declared in _MIME_EXT and declared != mime:
        raise ImageRejected(
            f"the file's content is {mime} but it was sent as {declared}"
        )
    _prove_decodable(data, fmt, width, height)
    return mime, width, height


def _prove_decodable(data: bytes, fmt: str, width: int, height: int) -> None:
    """Confirm the container is complete and the pixel data really decodes.

    PNG is proved by walking its own chunks and streaming the IDAT through
    zlib in small bounded pieces: a truncated, corrupt or empty pixel stream is
    detected without ever materialising the bitmap. JPEG is decoded at a
    reduced draft size, which detects a truncated entropy stream cheaply.
    WebP has no draft mode, so it is fully decoded only under
    :data:`_DECODE_PIXEL_BUDGET`; above that its RIFF container is checked
    instead of allocating a very large bitmap.
    """
    from PIL import Image

    if fmt == "PNG":
        _prove_png_stream(data)
        return
    _require_complete_container(data, fmt)
    if fmt == "WEBP" and width * height > _DECODE_PIXEL_BUDGET:
        return
    try:
        with Image.open(io.BytesIO(data)) as image:
            if fmt == "JPEG":
                image.draft("RGB", (1024, 1024))
            image.load()
    except Image.DecompressionBombError as exc:
        raise ImageRejected("the image is too large to be decoded safely") from exc
    except (OSError, ValueError, SyntaxError, IndexError) as exc:
        raise ImageRejected("that image file is damaged or truncated") from exc


def _prove_png_stream(data: bytes) -> None:
    """Verify every PNG chunk CRC and that the IDAT stream is complete.

    The decompressed length is checked against the size the header promises
    (non-interlaced images), and decompression is fed in fixed-size pieces with
    a bounded output so a compressed bomb can neither exhaust memory nor run
    unbounded. A PNG with no IDAT, a short one, or one that ends mid-stream is
    rejected here.
    """
    width = int.from_bytes(data[16:20], "big")
    height = int.from_bytes(data[20:24], "big")
    bit_depth = data[24]
    color_type = data[25]
    interlace = data[28]
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color_type)
    if channels is None:
        raise ImageRejected("that image file is damaged or truncated")
    expected = 0
    if not interlace:
        row = (width * channels * bit_depth + 7) // 8
        expected = height * (row + 1)

    index = 8
    seen_idat = False
    produced = 0
    inflater = zlib.decompressobj()
    while index + 8 <= len(data):
        length = int.from_bytes(data[index:index + 4], "big")
        kind = data[index + 4:index + 8]
        start = index + 8
        end = start + length
        if end + 4 > len(data):
            raise ImageRejected("that image file is damaged or truncated")
        payload = data[start:end]
        crc = int.from_bytes(data[end:end + 4], "big")
        if (zlib.crc32(kind + payload) & 0xFFFFFFFF) != crc:
            raise ImageRejected("that image file is damaged or truncated")
        if kind == b"IDAT":
            seen_idat = True
            produced += _inflate_bounded(inflater, payload)
            if expected and produced > expected:
                raise ImageRejected("that image file is damaged or truncated")
        elif kind == b"IEND":
            break
        index = end + 4

    if not seen_idat:
        raise ImageRejected("that image file is damaged or truncated")
    try:
        produced += len(inflater.flush())
    except zlib.error as exc:
        raise ImageRejected("that image file is damaged or truncated") from exc
    if not inflater.eof or produced <= 0:
        raise ImageRejected("that image file is damaged or truncated")
    if expected and produced != expected:
        raise ImageRejected("that image file is damaged or truncated")


def _inflate_bounded(inflater, payload: bytes, step: int = 65_536, cap: int = 1 << 20) -> int:
    """Decompress ``payload`` in bounded slices, returning the output length."""
    produced = 0
    try:
        for offset in range(0, len(payload), step):
            piece = payload[offset:offset + step]
            while piece:
                produced += len(inflater.decompress(piece, cap))
                piece = inflater.unconsumed_tail
    except zlib.error as exc:
        raise ImageRejected("that image file is damaged or truncated") from exc
    return produced


def _require_complete_container(data: bytes, fmt: str) -> None:
    """Reject a JPEG/WebP whose own container does not end where it should."""
    if fmt == "JPEG":
        if not data.rstrip(b"\x00").endswith(b"\xff\xd9"):
            raise ImageRejected("that image file is damaged or truncated")
        return
    if fmt == "WEBP":
        if len(data) < 12 or int.from_bytes(data[4:8], "little") + 8 > len(data):
            raise ImageRejected("that image file is damaged or truncated")


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    index = 2
    length = len(data)
    while index + 9 < length:
        if data[index] != 0xFF:
            index += 1
            continue
        marker = data[index + 1]
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
            index += 2
            continue
        segment = int.from_bytes(data[index + 2:index + 4], "big")
        if segment < 2:
            return None
        # SOF0..SOF3, SOF5..SOF7, SOF9..SOF11, SOF13..SOF15 (not DHT/JPG/DAC).
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            height = int.from_bytes(data[index + 5:index + 7], "big")
            width = int.from_bytes(data[index + 7:index + 9], "big")
            return (width, height) if width and height else None
        index += 2 + segment
    return None


def _webp_size(data: bytes) -> tuple[int, int] | None:
    chunk = data[12:16]
    if chunk == b"VP8X" and len(data) >= 30:
        width = 1 + int.from_bytes(data[24:27], "little")
        height = 1 + int.from_bytes(data[27:30], "little")
        return (width, height)
    if chunk == b"VP8 ":
        start = data.find(b"\x9d\x01\x2a")
        if start < 0 or len(data) < start + 7:
            return None
        width = int.from_bytes(data[start + 3:start + 5], "little") & 0x3FFF
        height = int.from_bytes(data[start + 5:start + 7], "little") & 0x3FFF
        return (width, height) if width and height else None
    if chunk == b"VP8L" and len(data) >= 25:
        bits = int.from_bytes(data[21:25], "little")
        width = 1 + (bits & 0x3FFF)
        height = 1 + ((bits >> 14) & 0x3FFF)
        return (width, height)
    return None


# ── Storage primitives ──────────────────────────────────────────────────────

def _db():
    from backend.db import client as db_client

    db = db_client.get_db()
    if db is None:
        raise RuntimeError("database unavailable")
    return db


def _upload_sync(key: str, data: bytes, mime: str) -> None:
    """Upload ONE object to Storage, accounting its bytes BEFORE transfer.

    Fail-closed: a governor that cannot be imported or a denied reservation
    refuses the upload instead of sending unaccounted bytes.
    """
    from backend.services import outbound_bandwidth_service as governor

    governor.reserve_outbound_bytes_sync("storage_upload", len(data))
    try:
        response = _db().storage.from_(bucket()).upload(
            key, data, {"content-type": mime, "upsert": "false"}
        )
    except BaseException:
        egress.record_exact(
            "supabase_storage", len(data), label="storage_upload", failed=1
        )
        raise
    status = getattr(response, "status_code", None)
    refused = isinstance(status, int) and status >= 400
    egress.record_exact(
        "supabase_storage", len(data), label="storage_upload", failed=1 if refused else 0
    )
    if refused:
        raise RuntimeError(f"storage upload refused ({status})")


def _delete_sync(key: str) -> bool:
    try:
        _db().storage.from_(bucket()).remove([key])
        return True
    except Exception as exc:  # noqa: BLE001 — a failed deletion is reported, never fatal
        logger.warning("appearance: could not delete stored object: %s", exc)
        return False


def _download_sync(key: str) -> bytes | None:
    data = _db().storage.from_(bucket()).download(key)
    if isinstance(data, (bytes, bytearray)) and data:
        return bytes(data)
    return None


def _entry_key(entry: Any) -> str | None:
    """The validated object key of one listing entry, or ``None``.

    Only a direct child of :data:`IMAGES_PREFIX` whose name is exactly a
    generated key is part of the gallery — folder placeholders, nested paths
    and anything a human put in the bucket are ignored.
    """
    if not isinstance(entry, dict):
        return None
    name = str(entry.get("name") or "").strip()
    if not name or "/" in name:
        return None
    key = f"{IMAGES_PREFIX}/{name}"
    return key if _KEY_RE.match(key) else None


def _list_sync() -> list[dict[str, Any]]:
    """List the gallery objects (newest first) from the Storage API."""
    raw = _db().storage.from_(bucket()).list(
        IMAGES_PREFIX,
        {"limit": 100, "sortBy": {"column": "created_at", "order": "desc"}},
    )
    items: list[dict[str, Any]] = []
    for entry in raw or []:
        key = _entry_key(entry)
        if key is None:
            continue
        metadata = entry.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        try:
            size = int(metadata.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        extension = key.rsplit(".", 1)[-1]
        items.append({
            "key": key,
            "token": token_from_key(key),
            "kind": media_kind_for_key(key),
            "mime": _EXT_MIME.get(extension, "application/octet-stream"),
            "size": size,
            "created_at": str(entry.get("created_at") or ""),
        })
    items.sort(key=lambda item: (item["created_at"], item["token"]), reverse=True)
    return items


async def gallery() -> dict[str, Any]:
    """The stored gallery plus the selected image, read from Storage itself.

    A listing failure is returned as ``error`` with an EMPTY ``items`` list and
    ``known=False``: the caller must never present that as an empty gallery.
    """
    selected_key = settings_service.appearance_preview_image_key()
    state: dict[str, Any] = {
        "items": [],
        "error": "",
        "known": False,
        "max": MAX_GALLERY_IMAGES,
        "selected_key": selected_key,
        "selected": token_from_key(selected_key),
        "missing_selected": False,
        "available": storage_available(),
    }
    if not storage_available():
        state["error"] = storage_help()
        return state
    try:
        entries = await asyncio.to_thread(_list_sync)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — an unreadable gallery is reported honestly
        logger.warning("appearance: gallery listing failed: %s", exc)
        state["error"] = (
            f"{sym.STATE_FAILED} The image gallery could not be read from Storage."
        )
        return state

    for entry in entries:
        entry["active"] = bool(selected_key) and entry["key"] == selected_key
    state["items"] = entries
    state["known"] = True
    state["count"] = len(entries)
    state["missing_selected"] = bool(selected_key) and not any(
        entry["active"] for entry in entries
    )
    return state


def _find(state: dict[str, Any], token: str) -> dict[str, Any] | None:
    for entry in state.get("items") or []:
        if entry.get("token") == token:
            return entry
    return None


def _normalize_token(token: str) -> str:
    value = str(token or "").strip()
    return value if _TOKEN_RE.match(value) else ""


def _gallery_unreadable(state: dict[str, Any]) -> tuple[bool, str]:
    return False, (
        f"{sym.STATE_FAILED} The image gallery could not be read, so nothing was "
        "changed. Try again in a moment."
    )


async def select_image(token: str) -> tuple[bool, str]:
    """Make one STORED image the preview; never uploads, copies or deletes."""
    if not storage_available():
        return False, f"{sym.STATE_FAILED} {storage_help()}"
    wanted = _normalize_token(token)
    if not wanted:
        return False, (
            f"{sym.STATE_FAILED} That image reference is not valid, so nothing "
            "was changed."
        )
    state = await gallery()
    if not state["known"]:
        return _gallery_unreadable(state)
    entry = _find(state, wanted)
    if entry is None:
        return False, (
            f"{sym.STATE_FAILED} That image is no longer in the gallery. The "
            "selection was not changed."
        )
    if entry["key"] == state["selected_key"]:
        notice = f"{sym.OP_SAVE} That image is already the preview."
        if selected_media_kind() == "video":
            if not await prepare_video_delivery():
                notice += " " + video_attachment_notice()
        return True, notice
    if not settings_service.set_appearance_preview_image_key(entry["key"]):
        return False, (
            f"{sym.STATE_FAILED} The selection could not be saved, so nothing "
            "was changed."
        )
    forget_image_cache()
    _selection_changed()
    notice = f"{sym.OP_SAVE} Preview image selected. Existing images were kept."
    if selected_media_kind() == "video":
        if not await prepare_video_delivery():
            notice += " " + video_attachment_notice()
    return True, notice


async def delete_image(token: str) -> tuple[bool, str]:
    """Delete exactly one gallery object; the active key is cleared first."""
    if not storage_available():
        return False, f"{sym.STATE_FAILED} {storage_help()}"
    wanted = _normalize_token(token)
    if not wanted:
        return False, (
            f"{sym.STATE_FAILED} That image reference is not valid, so nothing "
            "was deleted."
        )
    state = await gallery()
    if not state["known"]:
        return _gallery_unreadable(state)
    entry = _find(state, wanted)
    if entry is None:
        return False, (
            f"{sym.STATE_FAILED} That image is no longer in the gallery, so "
            "nothing was deleted."
        )

    was_active = entry["key"] == state["selected_key"]
    if was_active:
        if not settings_service.set_appearance_preview_image_key(""):
            return False, (
                f"{sym.STATE_FAILED} The selected image could not be cleared, so "
                "the image was not deleted."
            )
        forget_image_cache()
        _selection_changed()
    elif entry.get("kind") == "video":
        forget_video_cache(wanted)

    removed = await asyncio.to_thread(_delete_sync, entry["key"])
    # Deleted bytes are neither served nor retained in RAM.
    forget_image_cache(wanted)
    forget_video_cache(wanted)
    if not removed:
        if was_active:
            return False, (
                f"{sym.STATE_FAILED} Storage refused the deletion. The image is "
                "no longer selected, but it is still stored; try deleting it again."
            )
        return False, (
            f"{sym.STATE_FAILED} Storage refused the deletion, so the image is "
            "still there. Nothing else was changed."
        )
    if was_active:
        return True, (
            f"{sym.OP_DELETE} Preview image deleted. The preview is text-only "
            "until another image is selected."
        )
    return True, (
        f"{sym.OP_DELETE} Image deleted. The selected preview was not changed."
    )


async def clear_selection() -> tuple[bool, str]:
    """Drop the selected reference without touching any stored image."""
    if not settings_service.appearance_preview_image_key():
        return True, f"{sym.SEPARATOR} No image is selected."
    if not settings_service.set_appearance_preview_image_key(""):
        return False, (
            f"{sym.STATE_FAILED} The selection could not be cleared, so nothing "
            "was changed."
        )
    forget_image_cache()
    _selection_changed()
    return True, (
        f"{sym.OP_DELETE} Selection cleared. Every stored image is still in the "
        "gallery; the panels stay text-only until another is selected."
    )


async def install_image(data: bytes, declared_mime: str = "") -> tuple[bool, str]:
    """Validate, upload as a NEW object, then select it. Never evicts images."""
    if not storage_available():
        return False, f"{sym.STATE_FAILED} {storage_help()}"

    async with _UPLOAD_LOCK:
        state = await gallery()
        if not state["known"]:
            return False, (
                f"{sym.STATE_FAILED} The image gallery could not be read, so the "
                "upload was refused and nothing was changed."
            )
        if len(state["items"]) >= MAX_GALLERY_IMAGES:
            return False, (
                f"{sym.STATE_FAILED} The gallery already holds "
                f"{len(state['items'])}/{MAX_GALLERY_IMAGES} images. Delete one "
                "before uploading another."
            )

        try:
            mime, width, height = await asyncio.to_thread(
                validate_image, data, declared_mime
            )
        except ImageRejected as exc:
            return False, f"{sym.STATE_FAILED} {exc}."

        key = f"{IMAGES_PREFIX}/{uuid.uuid4().hex}.{_MIME_EXT[mime]}"
        try:
            from backend.services import outbound_bandwidth_service as _bw

            with _bw.appearance_preview_scope():
                await _bw.ensure_action_allowed(_bw.ACTION_STORAGE_UPLOAD, len(data))
                await asyncio.to_thread(_upload_sync, key, data, mime)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — an upload failure is reported
            logger.warning("appearance: preview upload failed: %s", exc)
            return False, _upload_failure_notice(exc)

        try:
            stored = await asyncio.to_thread(_list_sync)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — verify what we just wrote, best effort
            stored = []
        if not any(entry["key"] == key for entry in stored):
            await asyncio.to_thread(_delete_sync, key)
            return False, (
                f"{sym.STATE_FAILED} Storage did not confirm the upload, so the "
                "copy was discarded."
            )

        if not settings_service.set_appearance_preview_image_key(key):
            # The object must not outlive a reference we failed to persist.
            await asyncio.to_thread(_delete_sync, key)
            return False, (
                f"{sym.STATE_FAILED} The image could not be selected in settings, "
                "so the uploaded copy was discarded."
            )
        # A new selection is a new delivery identity: the previous image's
        # bytes and renditions must not survive in RAM.
        forget_image_cache()
        _selection_changed()

    return True, (
        f"{sym.OP_SAVE} Image uploaded and selected ({width}x{height}, "
        f"{len(stored)}/{MAX_GALLERY_IMAGES} stored). Original bytes kept as sent."
    )


# ── Selected-image memory cache (process-local, bounded) ─────────────────────
#
# The panel only ever delivers the SELECTED image, so that is the only one worth
# holding in RAM: the stored original plus the two Telegram renditions encoded
# from it. The gallery objects are never prefetched. The cache is keyed by the
# selected version, so a selection change can never serve stale bytes, and its
# budget is the 25 MiB original ceiling plus the 5 MiB inline-photo ceiling plus
# a thumbnail — the most ONE selected image can legitimately need. A process
# restart simply empties it; the durable copy stays in the private bucket.

IMAGE_CACHE_BUDGET_BYTES = MAX_IMAGE_BYTES + TELEGRAM_PHOTO_MAX_BYTES + (256 * 1024)

_CACHE_KINDS: tuple[str, ...] = ("original", "photo", "thumb")

_CACHE: dict[str, dict[str, Any]] = {}
_CACHE_LOCKS: dict[str, asyncio.Lock] = {}


def _cache_lock(version: str) -> asyncio.Lock:
    """The single-flight lock for one version's download + encoding work."""
    lock = _CACHE_LOCKS.get(version)
    if lock is None:
        lock = asyncio.Lock()
        _CACHE_LOCKS[version] = lock
    return lock


def _cached_piece(version: str, kind: str) -> bytes | None:
    entry = _CACHE.get(version)
    if not entry:
        return None
    data = entry.get(kind)
    if not data:
        return None
    entry["used"] = time.monotonic()
    return data


def cached_image_bytes() -> int:
    """Bytes currently held by the selected-image cache."""
    return sum(
        len(entry.get(kind) or b"")
        for entry in _CACHE.values()
        for kind in _CACHE_KINDS
    )


def forget_image_cache(version: str = "") -> None:
    """Drop one version's cached bytes/media, or every version (selection changed)."""
    _forget_video_state(version)
    if version:
        _CACHE.pop(version, None)
        _CACHE_LOCKS.pop(version, None)
        return
    _CACHE.clear()
    _CACHE_LOCKS.clear()


def _retain_only(version: str) -> None:
    for key in [key for key in _CACHE if key != version]:
        forget_image_cache(key)


def _remember(version: str, kind: str, data: bytes, mime: str = "") -> None:
    """Cache one piece of the SELECTED version, inside the explicit budget."""
    _retain_only(version)
    entry = _CACHE.setdefault(
        version, {"used": time.monotonic(), "mime": ""}
    )
    previous = entry.get(kind)
    entry[kind] = data
    if mime:
        entry["mime"] = mime
    entry["used"] = time.monotonic()
    if cached_image_bytes() > IMAGE_CACHE_BUDGET_BYTES:
        # Never grow past the budget: this piece is delivered uncached instead.
        entry[kind] = previous
        if mime:
            entry["mime"] = ""
        if not any(entry.get(piece) for piece in _CACHE_KINDS):
            _CACHE.pop(version, None)
        logger.info(
            "appearance: selected image rendition exceeds the in-memory cache "
            "budget; delivering it uncached"
        )


def _sniffed_mime(data: bytes) -> str:
    sniffed = sniff_image(data)
    return sniffed[0] if sniffed else "application/octet-stream"


async def _original_locked(version: str) -> tuple[bytes, str] | None:
    """Download the selected object ONCE per version; the caller holds the lock."""
    if version != preview_version() or not storage_available():
        return None
    cached = _cached_piece(version, "original")
    if cached is not None:
        return cached, _CACHE.get(version, {}).get("mime") or _sniffed_mime(cached)
    try:
        data = await asyncio.to_thread(
            _download_sync, settings_service.appearance_preview_image_key()
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — a missing object is a 404, not a crash
        logger.warning("appearance: preview download failed: %s", exc)
        return None
    if not data:
        return None
    if version != preview_version():
        # The selection changed while the download was in flight: never cache or
        # serve bytes that are no longer the selected image.
        return None
    mime = _sniffed_mime(data)
    _remember(version, "original", data, mime)
    return data, mime


async def _rendition_locked(version: str, kind: str) -> bytes | None:
    """Encode one Telegram rendition from the SAME cached original bytes."""
    cached = _cached_piece(version, kind)
    if cached is not None:
        return cached
    original = await _original_locked(version)
    if original is None:
        return None
    encoder = _encode_telegram_photo if kind == "photo" else _encode_telegram_thumb
    try:
        encoded = await asyncio.to_thread(encoder, original[0])
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — a bad image is a 404, not a crash
        logger.warning("appearance: telegram %s encoding failed: %s", kind, exc)
        return None
    if not encoded:
        return None
    if version != preview_version():
        return None
    _remember(version, kind, encoded)
    return encoded


async def image_payload(version: str) -> tuple[bytes, str] | None:
    """The stored image for the SELECTED version, with its content type.

    The first request downloads it; every later request for the same selected
    version is served from RAM, and concurrent requests share ONE download.
    """
    if (
        not version
        or version != preview_version()
        or selected_media_kind() != "image"
        or not storage_available()
    ):
        return None
    cached = _cached_piece(version, "original")
    if cached is not None:
        return cached, _CACHE.get(version, {}).get("mime") or _sniffed_mime(cached)
    async with _cache_lock(version):
        return await _original_locked(version)


def _encode_telegram_photo(data: bytes) -> bytes | None:
    """A JPEG rendition Telegram will accept as an inline photo.

    Delivery only: the stored object keeps the owner's original bytes exactly.
    Telegram re-encodes photos for its own preview anyway, and an inline photo
    fetch is limited to a JPEG document of a few megabytes. The image is
    encoded at quality 90 and, only if that still exceeds the fetch limit,
    progressively scaled down — never enlarged, never cropped.
    """
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover - pinned dependency
        return None

    with Image.open(io.BytesIO(data)) as image:
        image.load()
        if image.mode not in ("RGB", "L"):
            rgba = image.convert("RGBA")
            canvas = Image.new("RGB", rgba.size, (255, 255, 255))
            canvas.paste(rgba, mask=rgba.split()[-1])
            frame = canvas
        else:
            frame = image if image.mode == "RGB" else image.convert("RGB")

        scale = 1.0
        for _attempt in range(4):
            candidate = frame
            if scale < 1.0:
                size = (
                    max(1, int(frame.width * scale)),
                    max(1, int(frame.height * scale)),
                )
                candidate = frame.resize(size, Image.LANCZOS)
            buffer = io.BytesIO()
            candidate.save(buffer, "JPEG", quality=90, optimize=True)
            encoded = buffer.getvalue()
            if len(encoded) <= TELEGRAM_PHOTO_MAX_BYTES:
                return encoded
            scale *= 0.75
        logger.warning(
            "appearance: cannot fit the preview into Telegram's inline photo "
            "limit (%d bytes)",
            TELEGRAM_PHOTO_MAX_BYTES,
        )
        return None


def _encode_telegram_thumb(data: bytes) -> bytes | None:
    """A small JPEG thumbnail Telegram will accept for an inline photo result.

    Delivery only, exactly like the photo rendition: the stored object keeps the
    owner's original bytes. The longest side is capped at
    :data:`TELEGRAM_THUMB_MAX_SIDE` and the image is never enlarged.
    """
    try:
        from PIL import Image
    except ImportError:  # pragma: no cover - pinned dependency
        return None

    with Image.open(io.BytesIO(data)) as image:
        image.load()
        if image.mode not in ("RGB", "L"):
            rgba = image.convert("RGBA")
            canvas = Image.new("RGB", rgba.size, (255, 255, 255))
            canvas.paste(rgba, mask=rgba.split()[-1])
            frame = canvas
        else:
            frame = image if image.mode == "RGB" else image.convert("RGB")
        frame.thumbnail(
            (TELEGRAM_THUMB_MAX_SIDE, TELEGRAM_THUMB_MAX_SIDE), Image.LANCZOS
        )
        buffer = io.BytesIO()
        frame.save(buffer, "JPEG", quality=TELEGRAM_THUMB_QUALITY, optimize=True)
        return buffer.getvalue()


async def telegram_thumb(version: str) -> bytes | None:
    """The selected image encoded as the inline result's thumbnail document.

    ``None`` on a stale version, a missing object or an undecodable file, so the
    route answers 404 and the caller degrades to a text result instead of
    handing Telegram an empty or broken thumbnail URL. Encoded once per selected
    version from the same cached original the photo rendition uses.
    """
    if (
        not version
        or version != preview_version()
        or selected_media_kind() != "image"
        or not storage_available()
    ):
        return None
    cached = _cached_piece(version, "thumb")
    if cached is not None:
        return cached
    async with _cache_lock(version):
        if version != preview_version():
            return None
        return await _rendition_locked(version, "thumb")


async def telegram_photo(version: str) -> bytes | None:
    """The selected image encoded for Telegram's inline photo fetch.

    ``None`` on a stale version, a missing object or an undecodable file: the
    caller answers 404 rather than serving a wrong image, and the panel falls
    back to text instead of showing a broken photo.
    """
    if (
        not version
        or version != preview_version()
        or selected_media_kind() != "image"
        or not storage_available()
    ):
        return None
    cached = _cached_piece(version, "photo")
    if cached is not None:
        return cached
    async with _cache_lock(version):
        if version != preview_version():
            return None
        return await _rendition_locked(version, "photo")
# ── Video validation (container headers only; bytes are never changed) ───────

def _mp4_boxes(data: bytes, start: int, end: int):
    """Yield ``(type, payload_start, box_end)`` for one ISO-BMFF box range."""
    pos = start
    while pos + 8 <= end:
        size = int.from_bytes(data[pos:pos + 4], "big")
        box_type = data[pos + 4:pos + 8]
        header = 8
        if size == 1:
            if pos + 16 > end:
                break
            size = int.from_bytes(data[pos + 8:pos + 16], "big")
            header = 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            break
        yield box_type, pos + header, pos + size
        pos += size


def _mp4_metadata(data: bytes) -> tuple[int, int, int]:
    """Best-effort ``(width, height, duration_ms)`` from an MP4/MOV container.

    Parsing is read-only and bounded; a file without a readable ``moov`` box is
    still a valid video container and reports zero metadata, which Telegram
    accepts (the server reads the real stream).
    """
    width = height = duration_ms = 0
    moov = None
    for box_type, start, end in _mp4_boxes(data, 0, len(data)):
        if box_type == b"moov":
            moov = (start, end)
            break
    if moov is None:
        return width, height, duration_ms
    for box_type, start, end in _mp4_boxes(data, moov[0], moov[1]):
        if box_type == b"mvhd":
            payload = data[start:end]
            version = payload[0] if payload else 0
            if version == 1 and len(payload) >= 32:
                timescale = int.from_bytes(payload[20:24], "big")
                duration = int.from_bytes(payload[24:32], "big")
            elif len(payload) >= 20:
                timescale = int.from_bytes(payload[12:16], "big")
                duration = int.from_bytes(payload[16:20], "big")
            else:
                timescale = duration = 0
            if timescale > 0 and duration > 0:
                duration_ms = int(duration * 1000 // timescale)
        elif box_type == b"trak":
            track_w = track_h = 0
            is_video = False
            for child, c_start, c_end in _mp4_boxes(data, start, end):
                if child == b"tkhd":
                    payload = data[c_start:c_end]
                    if len(payload) >= 8:
                        track_w = int.from_bytes(payload[-8:-4], "big") >> 16
                        track_h = int.from_bytes(payload[-4:], "big") >> 16
                elif child == b"mdia":
                    for sub, s_start, s_end in _mp4_boxes(data, c_start, c_end):
                        if sub == b"hdlr":
                            payload = data[s_start:s_end]
                            if len(payload) >= 12 and payload[8:12] == b"vide":
                                is_video = True
            if is_video and (track_w or track_h):
                width, height = track_w, track_h
                break
    return width, height, duration_ms


def _ebml_vint(data: bytes, pos: int, *, keep_marker: bool) -> tuple[int, int] | None:
    """Read one EBML variable-length integer; ``None`` for a truncated value."""
    if pos >= len(data):
        return None
    first = data[pos]
    if first == 0:
        return None
    mask = 0x80
    length = 1
    while length <= 8 and not (first & mask):
        mask >>= 1
        length += 1
    if length > 8 or pos + length > len(data):
        return None
    value = first if keep_marker else (first & (mask - 1))
    for byte in data[pos + 1:pos + length]:
        value = (value << 8) | byte
    return value, pos + length


def _ebml_elements(data: bytes, start: int, end: int):
    pos = start
    while pos + 2 <= end:
        id_read = _ebml_vint(data, pos, keep_marker=True)
        if id_read is None:
            break
        element_id, after_id = id_read
        size_read = _ebml_vint(data, after_id, keep_marker=False)
        if size_read is None:
            break
        size, payload_start = size_read
        value_width = max(1, payload_start - after_id)
        unknown_size = size == (1 << (7 * value_width)) - 1
        if unknown_size or size > end - payload_start:
            payload_end = end
        else:
            payload_end = payload_start + size
        yield element_id, payload_start, payload_end
        if payload_end <= pos:
            break
        pos = payload_end


def _ebml_track_fields(data: bytes, start: int, end: int, depth: int, track: dict) -> None:
    if depth > 6:
        return
    for element_id, payload_start, payload_end in _ebml_elements(data, start, end):
        if payload_end <= payload_start:
            continue
        if element_id == 0x83:
            track["type"] = int.from_bytes(data[payload_start:payload_end], "big")
        elif element_id == 0xB0:
            track["width"] = int.from_bytes(data[payload_start:payload_end], "big")
        elif element_id == 0xBA:
            track["height"] = int.from_bytes(data[payload_start:payload_end], "big")
        elif element_id == 0xE0:
            _ebml_track_fields(data, payload_start, payload_end, depth + 1, track)


def _ebml_walk(data: bytes, start: int, end: int, depth: int, out: dict) -> None:
    if depth > 6:
        return
    for element_id, payload_start, payload_end in _ebml_elements(data, start, end):
        if payload_end <= payload_start:
            continue
        raw = data[payload_start:payload_end]
        if element_id == 0x1A45DFA3:  # EBML header
            _ebml_walk(data, payload_start, payload_end, depth + 1, out)
        elif element_id == 0x18538067:  # Segment
            _ebml_walk(data, payload_start, payload_end, depth + 1, out)
        elif element_id == 0x1549A966:  # Info
            _ebml_walk(data, payload_start, payload_end, depth + 1, out)
        elif element_id == 0x1654AE6B:  # Tracks
            for tid, t_start, t_end in _ebml_elements(data, payload_start, payload_end):
                if tid == 0xAE:
                    track: dict[str, int] = {}
                    _ebml_track_fields(data, t_start, t_end, depth + 1, track)
                    if track.get("type") == 1:
                        out["tracks"].append(
                            (int(track.get("width") or 0), int(track.get("height") or 0))
                        )
        elif element_id == 0x4282:  # DocType
            out["doc_type"] = raw.decode("ascii", errors="ignore").strip("\x00 ").lower()
        elif element_id == 0x2AD7B1:  # TimestampScale
            out["scale"] = int.from_bytes(raw, "big") or out["scale"]
        elif element_id == 0x4489:  # Duration
            try:
                if len(raw) == 4:
                    out["duration"] = float(struct.unpack(">f", raw)[0])
                elif len(raw) == 8:
                    out["duration"] = float(struct.unpack(">d", raw)[0])
            except struct.error:
                pass


def _ebml_metadata(data: bytes) -> tuple[str, int, int, int]:
    """Best-effort WebM/MKV metadata from the EBML header and Info/Tracks."""
    out: dict = {
        "doc_type": "", "scale": 1_000_000, "duration": 0.0, "tracks": [],
    }
    _ebml_walk(data, 0, len(data), 0, out)
    width, height = out["tracks"][0] if out["tracks"] else (0, 0)
    duration_ms = 0
    if out["duration"] > 0 and out["scale"] > 0:
        duration_ms = int(out["duration"] * out["scale"] / 1_000_000)
    mime = "video/webm" if out["doc_type"] == "webm" else "video/x-matroska"
    return mime, width, height, duration_ms


def sniff_video(data: bytes) -> tuple[str, int, int, int] | None:
    """Return ``(mime, width, height, duration_ms)`` from real container bytes.

    Recognises MP4, MOV, WebM and MKV. Metadata is best-effort and read-only;
    the container's bytes are never changed, and no duration or resolution
    bound is applied.
    """
    if not data or len(data) < 8:
        return None
    if data[4:8] == b"ftyp":
        first = next(_mp4_boxes(data, 0, len(data)), None)
        if first is None or first[0] != b"ftyp":
            return None
        brand = data[8:12]
        mime = "video/quicktime" if brand == b"qt  " else "video/mp4"
        width, height, duration_ms = _mp4_metadata(data)
        return mime, width, height, duration_ms
    if data[:4] == b"\x1a\x45\xdf\xa3":
        try:
            return _ebml_metadata(data)
        except Exception:  # noqa: BLE001 — malformed EBML is not a video
            return None
    return None


def validate_video(data: bytes, declared_mime: str = "") -> tuple[str, int, int, int]:
    """Validate a video container; raise :class:`VideoRejected` when unusable.

    Only Telegram's own byte ceiling is enforced. No duration, resolution,
    quality or compression limit is applied, and the bytes are never changed.
    """
    if not data:
        raise VideoRejected("the file is empty")
    if len(data) > MAX_VIDEO_BYTES:
        raise VideoRejected(
            f"the video is larger than {MAX_VIDEO_MB} MB "
            f"({len(data)} bytes received; Telegram's upload ceiling is "
            f"{MAX_VIDEO_BYTES})"
        )
    sniffed = sniff_video(data)
    if sniffed is None:
        raise VideoRejected("that file is not a readable MP4, MOV, WebM or MKV video")
    mime, width, height, duration_ms = sniffed
    declared = (declared_mime or "").strip().lower().split(";")[0]
    if declared in _VIDEO_MIME_EXT and declared != mime:
        raise VideoRejected(
            f"the file's content is {mime} but it was sent as {declared}"
        )
    return mime, width, height, duration_ms


async def install_video(data: bytes, declared_mime: str = "") -> tuple[bool, str]:
    """Validate an MP4, upload the original bytes as a NEW object, then select it.

    The stored object is capped at Telegram's 20 MB inline URL fetch limit. The
    bytes are preserved exactly (no transcode, resize or recompression) and the
    gallery cap is shared with images with no existing item evicted.
    """
    if not storage_available():
        return False, f"{sym.STATE_FAILED} {storage_help()}"

    async with _UPLOAD_LOCK:
        state = await gallery()
        if not state["known"]:
            return False, (
                f"{sym.STATE_FAILED} The media gallery could not be read, so the "
                "upload was refused and nothing was changed."
            )
        if len(state["items"]) >= MAX_GALLERY_IMAGES:
            return False, (
                f"{sym.STATE_FAILED} The gallery already holds "
                f"{len(state['items'])}/{MAX_GALLERY_IMAGES} items. Delete one "
                "before uploading another."
            )

        try:
            mime, width, height, duration_ms = await asyncio.to_thread(
                validate_video, data, declared_mime
            )
        except VideoRejected as exc:
            return False, f"{sym.STATE_FAILED} {exc}."
        if mime != "video/mp4":
            return False, (
                f"{sym.STATE_FAILED} Only MP4 videos can be attached to the "
                "Telegram inline preview."
            )

        key = f"{IMAGES_PREFIX}/{uuid.uuid4().hex}.mp4"
        try:
            from backend.services import outbound_bandwidth_service as _bw

            with _bw.appearance_preview_scope():
                await _bw.ensure_action_allowed(_bw.ACTION_STORAGE_UPLOAD, len(data))
                await asyncio.to_thread(_upload_sync, key, data, mime)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — an upload failure is reported
            logger.warning("appearance: video upload failed: %s", type(exc).__name__)
            return False, _upload_failure_notice(exc)

        try:
            stored = await asyncio.to_thread(_list_sync)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — verify what we just wrote, best effort
            stored = []
        if not any(entry["key"] == key for entry in stored):
            await asyncio.to_thread(_delete_sync, key)
            return False, (
                f"{sym.STATE_FAILED} Storage did not confirm the upload, so the "
                "copy was discarded."
            )

        if not settings_service.set_appearance_preview_image_key(key):
            await asyncio.to_thread(_delete_sync, key)
            return False, (
                f"{sym.STATE_FAILED} The video could not be selected in settings, "
                "so the uploaded copy was discarded."
            )
        forget_image_cache()
        _selection_changed()
        info = VideoInfo(
            mime=mime, width=int(width or 0), height=int(height or 0),
            duration=float(duration_ms or 0) / 1000.0,
        )
        thumb = await asyncio.to_thread(_make_video_thumbnail, info)
        created_at = next(
            (str(item.get("created_at") or "") for item in stored if item.get("key") == key),
            "",
        )
        _remember_video(
            token_from_key(key), data, info, thumb, key=key, created_at=created_at,
        )

    if width and height:
        details = f"{width}x{height}, {duration_ms / 1000:.1f}s"
    elif duration_ms:
        details = f"{duration_ms / 1000:.1f}s"
    else:
        details = "original bytes"
    notice = (
        f"{sym.OP_SAVE} Video uploaded and selected ({details}, "
        f"{len(stored)}/{MAX_GALLERY_IMAGES} stored). Telegram fetches the "
        "MP4 from its public HTTPS video URL; original bytes kept as sent."
    )
    if selected_media_kind() == "video" and settings_service.appearance_preview_enabled():
        if not await prepare_video_delivery():
            notice += " " + video_attachment_notice()
    return True, notice


# ── Video delivery (public HTTP inline media) ───────────────────────────────
#
# Telegram fetches a URL-backed inline video directly from Render; nothing is
# uploaded through Telegram and no Saved Messages path exists. Only the ACTIVE
# selected MP4 version is ever served, from a bounded per-version RAM cache.
# Public, versioned URLs:
#   <base>/appearance/video/<version>/file.mp4
#   <base>/appearance/video/<version>/thumb.jpg
# The cache holds at most one selected video + its JPEG poster (<= 20.5 MiB).

_VIDEO_CACHE: dict[str, dict[str, Any]] = {}
_VIDEO_LOCKS: dict[str, asyncio.Lock] = {}
_VIDEO_FAILED: set[str] = set()
_VIDEO_ERRORS: dict[str, str] = {}


class VideoDeliveryError(RuntimeError):
    """The selected video cannot be delivered through the HTTP inline path."""

    def __init__(self, message: str, status_code: int = 404) -> None:
        super().__init__(message)
        self.status_code = int(status_code)


@dataclass(frozen=True)
class VideoInfo:
    mime: str
    width: int
    height: int
    duration: float


@dataclass(frozen=True)
class VideoDelivery:
    """The HTTP media descriptors for one Helper-owned inline video result."""

    video_url: str
    thumb_url: str
    width: int
    height: int
    duration: float
    size: int
    thumb_size: int


def _video_lock(version: str) -> asyncio.Lock:
    lock = _VIDEO_LOCKS.get(version)
    if lock is None:
        lock = asyncio.Lock()
        _VIDEO_LOCKS[version] = lock
    return lock


def _set_video_error(version: str, reason: str) -> None:
    if not version:
        return
    _VIDEO_ERRORS.clear()
    _VIDEO_ERRORS[version] = str(reason or "")[:240]
    _VIDEO_FAILED.add(version)


def _clear_video_error(version: str = "") -> None:
    if version:
        _VIDEO_ERRORS.pop(version, None)
        _VIDEO_FAILED.discard(version)
    else:
        _VIDEO_ERRORS.clear()
        _VIDEO_FAILED.clear()


def _forget_video_state(version: str = "") -> None:
    if version:
        _VIDEO_CACHE.pop(version, None)
        _VIDEO_LOCKS.pop(version, None)
        _VIDEO_FAILED.discard(version)
        _VIDEO_ERRORS.pop(version, None)
        return
    _VIDEO_CACHE.clear()
    _VIDEO_LOCKS.clear()
    _VIDEO_FAILED.clear()
    _VIDEO_ERRORS.clear()


def forget_video_cache(version: str = "") -> None:
    """Drop one version's cached video, or every version, from RAM."""
    if version:
        _VIDEO_CACHE.pop(version, None)
        _VIDEO_LOCKS.pop(version, None)
        return
    _VIDEO_CACHE.clear()
    _VIDEO_LOCKS.clear()


def invalidate_video_delivery(version: str = "") -> None:
    """Invalidate cached delivery bytes after Telegram refuses a media result."""
    if version:
        forget_video_cache(version)
        _VIDEO_ERRORS.pop(version, None)
        _VIDEO_FAILED.discard(version)
        return
    forget_video_cache()
    _VIDEO_ERRORS.clear()
    _VIDEO_FAILED.clear()


def cached_video_bytes() -> int:
    """Bytes held by the bounded selected-video RAM cache."""
    return sum(
        len(entry.get("data") or b"") + len(entry.get("thumb") or b"")
        for entry in _VIDEO_CACHE.values()
    )


def _video_cache_valid(version: str, key: str) -> bool:
    entry = _VIDEO_CACHE.get(version)
    return bool(entry and entry.get("key") == key and entry.get("data"))


def _make_video_thumbnail(info: VideoInfo) -> bytes:
    """A small valid JPEG poster for Telegram's required inline video thumb.

    Telegram uses this thumbnail until it caches the MP4 and generates its own
    frame; the placeholder is deterministic and never decodes video data.
    """
    try:
        from PIL import Image, ImageDraw

        image = Image.new("RGB", (VIDEO_THUMB_SIDE, 180), (16, 22, 30))
        draw = ImageDraw.Draw(image)
        draw.rectangle([0, 0, VIDEO_THUMB_SIDE - 1, 179], fill=(16, 22, 30))
        draw.polygon([(132, 54), (132, 126), (206, 90)], fill=(236, 240, 245))
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=80, optimize=True)
        encoded = buffer.getvalue()
        if encoded.startswith(b"\xff\xd8"):
            return encoded
    except Exception:  # noqa: BLE001 — always return a valid JPEG
        pass
    return _FALLBACK_JPEG


def _remember_video(
    version: str, data: bytes, info: VideoInfo, thumb: bytes, *, key: str = "",
    created_at: str = "",
) -> None:
    for old in [name for name in _VIDEO_CACHE if name != version]:
        forget_video_cache(old)
    if len(data) + len(thumb) > _VIDEO_CACHE_BUDGET_BYTES:
        logger.info("appearance: selected video exceeds the RAM cache budget; will not cache")
        return
    _VIDEO_CACHE[version] = {
        "key": key or settings_service.appearance_preview_image_key(),
        "data": data,
        "info": info,
        "thumb": thumb,
        "created_at": str(created_at or ""),
        "used": time.monotonic(),
    }


def _selected_video_key(version: str) -> str:
    """The selected storage key for this version, or "" when not active."""
    if not version or not _TOKEN_RE.match(version):
        return ""
    key = settings_service.appearance_preview_image_key()
    if not key or token_from_key(key) != version:
        return ""
    if media_kind_for_key(key) != "video":
        return ""
    if not key.lower().endswith(".mp4"):
        return ""
    return key


async def _ensure_video_cache(version: str, key: str) -> dict[str, Any]:
    """Return the cached active video, downloading it at most once per version."""
    cached = _VIDEO_CACHE.get(version)
    if cached is not None and cached.get("key") == key:
        cached["used"] = time.monotonic()
        return cached
    lock = _video_lock(version)
    async with lock:
        if _selected_video_key(version) != key:
            raise VideoDeliveryError("the requested video version is not the active selection")
        cached = _VIDEO_CACHE.get(version)
        if cached is not None and cached.get("key") == key:
            cached["used"] = time.monotonic()
            return cached
        if not storage_available():
            raise VideoDeliveryError("video storage is unavailable", 503)

        # Refuse an oversized stored object from Storage metadata BEFORE pulling
        # its bytes into RAM.
        created_at = ""
        try:
            listed = await asyncio.to_thread(_list_sync)
            for item in listed:
                if item.get("key") == key:
                    created_at = str(item.get("created_at") or "")
                    if int(item.get("size") or 0) > MAX_VIDEO_BYTES:
                        raise VideoDeliveryError(
                            f"the selected video is larger than the {MAX_VIDEO_MB} MB inline limit",
                            413,
                        )
        except VideoDeliveryError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — missing metadata must not hide a valid object
            pass

        try:
            data = await asyncio.to_thread(_download_sync, key)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("appearance: stored video download failed: %s", exc)
            raise VideoDeliveryError("the selected video could not be read from storage", 503) from exc
        if not data:
            raise VideoDeliveryError("the selected video is missing from storage", 404)
        if len(data) > MAX_VIDEO_BYTES:
            raise VideoDeliveryError(
                f"the selected video is larger than the {MAX_VIDEO_MB} MB inline limit", 413,
            )
        if _selected_video_key(version) != key:
            raise VideoDeliveryError("the selected video changed while loading", 404)
        try:
            sniffed = await asyncio.to_thread(sniff_video, data)
        except Exception:  # noqa: BLE001
            sniffed = None
        if sniffed is None:
            raise VideoDeliveryError("the selected object is not a readable video", 415)
        mime, width, height, duration_ms = sniffed
        if mime != "video/mp4":
            raise VideoDeliveryError("only MP4 videos can be served for inline preview", 415)
        info = VideoInfo(
            mime=mime, width=int(width or 0), height=int(height or 0),
            duration=float(duration_ms or 0) / 1000.0,
        )
        thumb = await asyncio.to_thread(_make_video_thumbnail, info)
        _remember_video(
            version, bytes(data), info, thumb, key=key, created_at=created_at,
        )
        entry = _VIDEO_CACHE.get(version)
        if entry is None:
            raise VideoDeliveryError("the selected video exceeds the RAM cache budget", 413)
        return entry


def _build_video_delivery(version: str, entry: dict[str, Any]) -> VideoDelivery:
    base = public_base_url()
    if not base:
        raise VideoDeliveryError(
            "PUBLIC_BASE_URL (https) is not configured for Telegram video fetch", 503,
        )
    video_url = telegram_video_url(version)
    thumb_url = telegram_video_thumb_url(version)
    if not video_url or not thumb_url:
        raise VideoDeliveryError("the public video URL is unavailable", 503)
    info: VideoInfo = entry["info"]
    return VideoDelivery(
        video_url=video_url,
        thumb_url=thumb_url,
        width=int(info.width or 0),
        height=int(info.height or 0),
        duration=float(info.duration or 0.0),
        size=len(entry["data"]),
        thumb_size=len(entry["thumb"]),
    )


async def video_delivery_data(version: str) -> dict[str, Any]:
    """Cached selected-MP4 bytes, metadata and poster for one active version.

    Stale, disabled, non-MP4 or unknown versions are refused before any Storage
    access. The selected object is downloaded once per active version, so
    HEAD/Range requests and repeated Menu opens never download it again.
    """
    key = _selected_video_key(version)
    if not key:
        raise VideoDeliveryError("the requested video version is not the active selection")
    if not settings_service.appearance_preview_enabled():
        raise VideoDeliveryError("the video preview is disabled")
    return await _ensure_video_cache(version, key)


async def prepare_video_delivery(version: str | None = None) -> bool:
    """Best-effort single-flight HTTP video preparation; never raises."""
    target = version or preview_version()
    key = _selected_video_key(target)
    if not key:
        if target:
            _set_video_error(target, "no valid MP4 video is selected")
        return False
    try:
        entry = await _ensure_video_cache(target, key)
        _build_video_delivery(target, entry)
        if _selected_video_key(target) != key:
            raise VideoDeliveryError("the selection changed while preparing the video")
        _clear_video_error(target)
        return True
    except asyncio.CancelledError:
        raise
    except VideoDeliveryError as exc:
        _set_video_error(target, str(exc))
        return False
    except Exception as exc:  # noqa: BLE001
        logger.warning("appearance: HTTP video preparation failed: %s", type(exc).__name__)
        _set_video_error(target, "the selected video could not be prepared")
        return False


def _video_delivery_from_cache(version: str) -> VideoDelivery | None:
    key = _selected_video_key(version)
    if not key or not _video_cache_valid(version, key):
        return None
    entry = _VIDEO_CACHE.get(version)
    if entry is None:
        return None
    try:
        return _build_video_delivery(version, entry)
    except VideoDeliveryError as exc:
        _set_video_error(version, str(exc))
        return None


def note_failure(reason: str, selection_key: str = "") -> None:
    """Record one explicit delivery failure for the current selected video."""
    version = token_from_key(selection_key) if selection_key else preview_version()
    if version:
        _set_video_error(version, reason)


# ── Bounded per-route HTTP diagnostics ──────────────────────────────────────
# Aggregate only: fixed route/method/status/kind keys, no URL, query, token or
# client data. One summary flush per 5-minute window with activity, driven by
# the requests themselves (no timer, task or scheduler).

_HTTP_STATS_INTERVAL_S = 300.0
_HTTP_STATS_MAX_KEYS = 64
_HTTP_STATS: dict[tuple[str, str, int, str, str], dict[str, int]] = {}
_HTTP_STATS_FLUSHED_AT: float = time.monotonic()


def reset_appearance_http_diagnostics() -> None:
    global _HTTP_STATS_FLUSHED_AT
    _HTTP_STATS.clear()
    _HTTP_STATS_FLUSHED_AT = time.monotonic()


def appearance_http_stats() -> list[dict[str, Any]]:
    """Current window's bounded aggregate counters (for tests/diagnostics)."""
    return [
        {
            "route": key[0],
            "method": key[1],
            "status": key[2],
            "response_kind": key[3],
            "cache_outcome": key[4],
            "response_bytes": bucket.get("bytes", 0),
            "request_count": bucket.get("count", 0),
        }
        for key, bucket in sorted(_HTTP_STATS.items())
    ]


def _flush_appearance_http_stats(now: float) -> None:
    global _HTTP_STATS_FLUSHED_AT
    elapsed = max(1, int(now - _HTTP_STATS_FLUSHED_AT))
    _HTTP_STATS_FLUSHED_AT = now
    if not _HTTP_STATS:
        return
    for key, bucket in sorted(_HTTP_STATS.items()):
        route, method, status_code, response_kind, cache_outcome = key
        logger.info(
            "[APPEARANCE_HTTP] window_seconds=%d route=%s method=%s status=%d "
            "response_bytes=%d response_kind=%s cache_outcome=%s request_count=%d",
            elapsed, route, method, status_code,
            bucket.get("bytes", 0), response_kind, cache_outcome,
            bucket.get("count", 0),
        )
    _HTTP_STATS.clear()


def record_appearance_http(
    route: str, method: str, status_code: int, sent_bytes: int, *,
    partial: bool = False,
) -> None:
    """Record one Appearance media HTTP response in bounded aggregates."""
    try:
        clean_route = route if route in ("video", "thumb") else "other"
        clean_method = str(method or "").upper()
        if clean_method not in ("GET", "HEAD"):
            clean_method = "OTHER"
        code = int(status_code or 0)
        if partial:
            kind = "partial"
        elif clean_method == "GET" and sent_bytes > 0:
            kind = "full"
        else:
            kind = "none"
        outcome = str(code) if code in (200, 206, 304) else "error"
        key = (clean_route, clean_method, code, kind, outcome)
        bucket = _HTTP_STATS.get(key)
        if bucket is None:
            if len(_HTTP_STATS) >= _HTTP_STATS_MAX_KEYS:
                return
            bucket = {"bytes": 0, "count": 0}
            _HTTP_STATS[key] = bucket
        bucket["bytes"] += max(0, int(sent_bytes or 0))
        bucket["count"] += 1
        now = time.monotonic()
        if now - _HTTP_STATS_FLUSHED_AT >= _HTTP_STATS_INTERVAL_S:
            _flush_appearance_http_stats(now)
    except Exception:  # noqa: BLE001 — diagnostics never affect delivery
        pass


def parse_byte_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Parse one HTTP bytes Range into inclusive (start, end); None when absent.

    Raises ``ValueError`` for malformed, multi-range or unsatisfiable values so
    the endpoint can answer 416 safely.
    """
    if header is None:
        return None
    value = str(header).strip()
    if not value:
        return None
    if not value.lower().startswith("bytes="):
        raise ValueError("unsupported range unit")
    spec = value[6:].strip()
    if not spec or "," in spec:
        raise ValueError("only one byte range is supported")
    if "-" not in spec:
        raise ValueError("malformed byte range")
    start_text, _, end_text = spec.partition("-")
    start_text = start_text.strip()
    end_text = end_text.strip()
    total = int(size or 0)
    if total <= 0:
        raise ValueError("empty resource")
    if start_text == "":
        if not end_text.isdigit():
            raise ValueError("malformed suffix range")
        suffix = int(end_text)
        if suffix <= 0:
            raise ValueError("empty suffix range")
        return max(0, total - suffix), total - 1
    if not start_text.isdigit():
        raise ValueError("malformed range start")
    start = int(start_text)
    if end_text:
        if not end_text.isdigit():
            raise ValueError("malformed range end")
        end = int(end_text)
    else:
        end = total - 1
    if start >= total or start > end:
        raise ValueError("unsatisfiable range")
    return start, min(end, total - 1)
