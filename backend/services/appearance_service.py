"""Appearance personalization for the Glass UI.

Two independent areas, both stored on the EXISTING singleton settings row
(`settings_service` → `panel_settings_repository` → `panel_settings`):

* **global header** — a shared static title/description prepended to the
  customizable main pages;
* **per-main-page text** — title/body overrides for the pages reachable as
  top-level categories from the main menu.

Composition happens at the panel render boundary: ``panels._handle_panel``
for callback navigation and ``inline_engine._inline_router`` for the initial
inline result. Dynamic operational content (action results, confirmations,
paginated pickers) is never rewritten — only the home view of an eligible
main page is customizable. The selected preview video is delivered through
the proven HTTP inline-media architecture: Telegram fetches the versioned MP4
and its JPEG thumbnail from the public Render endpoints and attaches both to
the Helper-owned inline panel message with the panel caption and keyboard.
The Self-Bot owns only the persisted selection key; no Telegram file is
uploaded and no self-chat storage path exists.
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any

from backend.helper import symbols as sym
from backend.services import appearance_media_refs, settings_service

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


def with_preview(panel_id: str, extra: str, title: str, body: str) -> tuple[str, str]:
    """Compose the view's TEXT only.

    A panel is a text message with buttons: no media URL is ever composed into
    the text, and Telegram's own web-page card is never requested for a main
    page.
    """
    return compose_text(panel_id, extra, title, body)


async def apply_to_inline_results(
    panel_id: str,
    extra: str,
    results: list,
    *,
    failure_reason: str = "",
    allow_video: bool = True,
) -> list:
    """Apply the Appearance layer to freshly built inline results.

    The initial panel is an inline result, so it never passes through
    ``panels._handle_panel``. The title is recovered from the panel registry
    (or the canonical default) and the body is the remaining text, so the first
    render and every later callback edit share the same composition.

    For an eligible main-page home view with an enabled selected video, the
    result is rebuilt as an HTTP media inline result: Telegram fetches the
    versioned MP4 and its JPEG thumbnail from Render, and the existing caption
    and original inline keyboard stay on that SAME Helper-owned message. No
    media URL ever enters message text. When preparation genuinely fails, the
    result remains text with an explicit ``Video preview failed`` notice —
    never a silent success and never a stale video.
    """
    if not is_eligible(panel_id) or extra or not results:
        return results

    requested = bool(allow_video) and not failure_reason and preview_requested(panel_id, extra)
    selection = appearance_media_refs.current_selection() if requested else None
    output: list = []
    composed_any = False
    built_state: tuple[str, str] = ("text", "")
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

        if failure_reason:
            _apply_failure_notice(result, composed, failure_reason)
            built_state = (
                "failed",
                selection.key if selection is not None else appearance_media_refs.current_selection_key(),
            )
            output.append(result)
            continue

        if requested and selection is not None:
            reason = ""
            delivery = None
            if len(composed) > MAX_CAPTION_CHARS:
                reason = (
                    f"caption needs {len(composed)} characters "
                    f"(limit {MAX_CAPTION_CHARS})"
                )
            else:
                try:
                    delivery = await prepare_video_delivery(selection)
                except Exception as exc:  # noqa: BLE001 — honest delivery failure
                    reason = str(exc) or type(exc).__name__
            if delivery is not None:
                current = appearance_media_refs.current_selection()
                if current.key != selection.key or current.revision != selection.revision:
                    delivery = None
                    reason = "the selection changed while preparing the video"
            if delivery is not None:
                output.append(_as_video_result(result, composed, delivery))
                built_state = ("video", selection.key)
                continue
            reason = reason or "the selected video could not be prepared"
            appearance_media_refs.note_failure(reason, selection.key)
            _apply_failure_notice(result, composed, reason)
            built_state = ("failed", selection.key)
            output.append(result)
            continue

        message.message = composed
        if hasattr(message, "no_webpage"):
            message.no_webpage = True
        output.append(result)

    if composed_any:
        _BUILT[panel_id] = built_state
    return output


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


# ── Preview video storage and delivery ───────────────────────────────────────

VIDEOS_PREFIX = "appearance/video"
MAX_GALLERY_VIDEOS = 10
#: Telegram fetches an inline video directly from the URL and caps that fetch
#: at 20 MB, so the stored object is bounded to the same limit at upload time.
MAX_VIDEO_MB = 20
MAX_VIDEO_BYTES = MAX_VIDEO_MB * 1024 * 1024
MAX_CAPTION_CHARS = 1024
VIDEO_THUMB_SIDE = 320
_VIDEO_CACHE_BUDGET_BYTES = MAX_VIDEO_BYTES + (512 * 1024)

_KEY_RE = re.compile(r"^appearance/video/([0-9a-f]{32})\.mp4$")
_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")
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

#: State the inline builder actually produced per panel id; the lifecycle claims
#: it once the message exists. This is panel-delivery identity, not a media ref.
_BUILT: dict[str, tuple[str, str]] = {}


class VideoRejected(ValueError):
    """The supplied file is not an acceptable MP4 video."""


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


def bucket() -> str:
    """The existing private Storage bucket used for Appearance objects."""
    return (
        os.getenv("APPEARANCE_MEDIA_BUCKET", "").strip()
        or os.getenv("ARCHIVE_MEDIA_BUCKET", "").strip()
    )


def storage_available() -> bool:
    if not bucket():
        return False
    try:
        from backend.db import client as db_client

        return db_client.get_db() is not None
    except Exception:
        return False


def storage_help() -> str:
    if not bucket():
        return (
            "Video storage is not configured: set APPEARANCE_MEDIA_BUCKET "
            "(or ARCHIVE_MEDIA_BUCKET) and the Supabase service role."
        )
    return "Video storage is unavailable: the Supabase client is not connected."


def token_from_key(key: str) -> str:
    match = _KEY_RE.match(str(key or ""))
    return match.group(1) if match else ""


def _normalize_token(token: str) -> str:
    value = str(token or "").strip()
    return value if _TOKEN_RE.match(value) else ""


def _db():
    from backend.db import client as db_client

    db = db_client.get_db()
    if db is None:
        raise RuntimeError("database unavailable")
    return db


def _upload_sync(key: str, data: bytes, mime: str) -> None:
    response = _db().storage.from_(bucket()).upload(
        key, data, {"content-type": mime, "upsert": "false"},
    )
    status = getattr(response, "status_code", None)
    if isinstance(status, int) and status >= 400:
        raise RuntimeError(f"storage upload refused ({status})")


def _delete_sync(key: str) -> bool:
    try:
        _db().storage.from_(bucket()).remove([key])
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("appearance: could not delete stored video: %s", exc)
        return False


def _download_sync(key: str) -> bytes | None:
    data = _db().storage.from_(bucket()).download(key)
    if isinstance(data, (bytes, bytearray)) and data:
        return bytes(data)
    return None


def _entry_key(entry: Any) -> str | None:
    if not isinstance(entry, dict):
        return None
    name = str(entry.get("name") or "").strip()
    if not name or "/" in name:
        return None
    key = f"{VIDEOS_PREFIX}/{name}"
    return key if _KEY_RE.match(key) else None


def _list_sync() -> list[dict[str, Any]]:
    raw = _db().storage.from_(bucket()).list(
        VIDEOS_PREFIX,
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
        items.append({
            "key": key,
            "token": token_from_key(key),
            "mime": "video/mp4",
            "size": size,
            "created_at": str(entry.get("created_at") or ""),
        })
    items.sort(key=lambda item: (item["created_at"], item["token"]), reverse=True)
    return items


def _iter_mp4_boxes(data: bytes, start: int, end: int, depth: int = 0):
    offset = start
    while offset + 8 <= end:
        size = int.from_bytes(data[offset:offset + 4], "big")
        kind = data[offset + 4:offset + 8]
        header = 8
        if size == 1:
            if offset + 16 > end:
                return
            size = int.from_bytes(data[offset + 8:offset + 16], "big")
            header = 16
        elif size == 0:
            size = end - offset
        if size < header or offset + size > end:
            return
        yield kind, offset + header, offset + size, depth
        if kind in (b"moov", b"trak", b"mdia") and depth < 6:
            yield from _iter_mp4_boxes(data, offset + header, offset + size, depth + 1)
        offset += size


def _mp4_metadata(data: bytes) -> tuple[int, int, float]:
    width = height = 0
    duration = 0.0
    timescale = 0
    raw_duration = 0
    for kind, start, end, _depth in _iter_mp4_boxes(data, 0, len(data)):
        if kind == b"tkhd" and end - start >= 84 and width == 0:
            version = data[start]
            offset = start + (88 if version == 1 else 76)
            if offset + 8 <= end:
                width = int.from_bytes(data[offset:offset + 4], "big") >> 16
                height = int.from_bytes(data[offset + 4:offset + 8], "big") >> 16
        elif kind == b"mvhd" and end - start >= 20:
            version = data[start]
            if version == 1 and end - start >= 32:
                timescale = int.from_bytes(data[start + 20:start + 24], "big")
                raw_duration = int.from_bytes(data[start + 24:start + 32], "big")
            elif version == 0:
                timescale = int.from_bytes(data[start + 12:start + 16], "big")
                raw_duration = int.from_bytes(data[start + 16:start + 20], "big")
    if timescale > 0 and raw_duration > 0:
        duration = raw_duration / timescale
    return width, height, duration


def inspect_video(data: bytes, declared_mime: str = "") -> VideoInfo:
    """Validate MP4 content bounds and read its basic video metadata."""
    if not data:
        raise VideoRejected("the video is empty")
    if len(data) > MAX_VIDEO_BYTES:
        raise VideoRejected(
            f"the video is larger than {MAX_VIDEO_MB} MB "
            f"({len(data)} bytes received, limit {MAX_VIDEO_BYTES})"
        )
    declared = (declared_mime or "").strip().lower().split(";")[0]
    if declared and declared not in (
        "video/mp4", "video/quicktime", "application/mp4", "application/octet-stream",
    ):
        raise VideoRejected(f"that file is {declared}, not an MP4 video")
    has_ftyp = len(data) >= 12 and data[4:8] == b"ftyp"
    if not has_ftyp:
        raise VideoRejected("that file is not a readable MP4 video")
    width, height, duration = _mp4_metadata(data)
    return VideoInfo(mime="video/mp4", width=width, height=height, duration=duration)


# ── Public HTTP media URLs and selected-video cache ──────────────────────────

def public_base_url() -> str:
    """The public HTTPS origin Telegram fetches video from ("" if unset)."""
    for name in ("PUBLIC_BASE_URL", "RENDER_EXTERNAL_URL"):
        value = (os.getenv(name) or "").strip().rstrip("/")
        if value:
            if value.startswith("https://"):
                return value
            logger.warning(
                "appearance: %s is not an https:// URL — video delivery disabled",
                name,
            )
            return ""
    return ""


def preview_version() -> str:
    return token_from_key(appearance_media_refs.current_selection_key())


def telegram_video_url(version: str = "") -> str:
    """The versioned public MP4 URL for one selected object ("" if unavailable)."""
    base = public_base_url()
    ver = str(version or preview_version() or "")
    if not base or not _TOKEN_RE.match(ver):
        return ""
    return f"{base}/appearance/video/{ver}/file.mp4"


def telegram_video_thumb_url(version: str = "") -> str:
    """The required versioned JPEG thumbnail URL for an inline video result."""
    base = public_base_url()
    ver = str(version or preview_version() or "")
    if not base or not _TOKEN_RE.match(ver):
        return ""
    return f"{base}/appearance/video/{ver}/thumb.jpg"


def _active_selection_key(version: str) -> str:
    """The selected Storage key, only when it is the active video version."""
    ver = str(version or "")
    if not _TOKEN_RE.match(ver):
        return ""
    if not settings_service.appearance_preview_enabled():
        return ""
    key = appearance_media_refs.current_selection_key()
    return key if token_from_key(key) == ver else ""


def preview_requested(panel_id: str, extra: str = "") -> bool:
    """Whether a main-page home view should carry the selected video."""
    return bool(
        is_eligible(panel_id)
        and not extra
        and settings_service.appearance_preview_enabled()
        and token_from_key(appearance_media_refs.current_selection_key())
    )


def preview_active() -> bool:
    return (
        preview_requested("menu", "")
        and storage_available()
        and bool(public_base_url())
    )


def preview_status() -> dict[str, Any]:
    enabled = settings_service.appearance_preview_enabled()
    key = appearance_media_refs.current_selection_key()
    token = token_from_key(key)
    return {
        "enabled": enabled,
        "stored": bool(token),
        "selected": token,
        "active": bool(enabled and token and storage_available() and public_base_url()),
        "public_base": bool(public_base_url()),
        "storage": storage_available(),
        "mode": "video" if (enabled and token) else "text",
        "max_videos": MAX_GALLERY_VIDEOS,
        "last_error": appearance_media_refs.last_failure().get("reason", ""),
    }


_VIDEO_CACHE: dict[str, dict[str, Any]] = {}
_VIDEO_LOCKS: dict[str, asyncio.Lock] = {}


def _video_lock(version: str) -> asyncio.Lock:
    lock = _VIDEO_LOCKS.get(version)
    if lock is None:
        lock = asyncio.Lock()
        _VIDEO_LOCKS[version] = lock
    return lock


def cached_video_bytes() -> int:
    """Bytes held by the bounded selected-video RAM cache."""
    return sum(
        len(entry.get("data") or b"") + len(entry.get("thumb") or b"")
        for entry in _VIDEO_CACHE.values()
    )


def forget_video_cache(version: str = "") -> None:
    """Drop one version's cached video, or every version (selection changed)."""
    if version:
        _VIDEO_CACHE.pop(version, None)
        _VIDEO_LOCKS.pop(version, None)
        return
    _VIDEO_CACHE.clear()
    _VIDEO_LOCKS.clear()


def _make_thumbnail(info: VideoInfo) -> bytes:
    """A small valid JPEG poster for the required inline video thumbnail.

    Telegram uses this thumbnail only until it caches the MP4 and generates its
    own frame; the placeholder is deterministic and never decodes video data.
    """
    try:
        from PIL import Image, ImageDraw

        image = Image.new("RGB", (320, 180), (16, 22, 30))
        draw = ImageDraw.Draw(image)
        draw.rectangle([0, 0, 319, 179], fill=(16, 22, 30))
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
    version: str, data: bytes, info: VideoInfo, thumb: bytes,
) -> None:
    for old in [key for key in _VIDEO_CACHE if key != version]:
        forget_video_cache(old)
    if len(data) + len(thumb) > _VIDEO_CACHE_BUDGET_BYTES:
        logger.info("appearance: selected video exceeds the RAM cache budget; will not cache")
        return
    _VIDEO_CACHE[version] = {
        "data": data,
        "info": info,
        "thumb": thumb,
        "used": time.monotonic(),
    }


async def video_delivery_data(version: str) -> dict[str, Any]:
    """Cached selected MP4 bytes, metadata and thumbnail for one active version.

    A request for a stale, disabled or unknown version is refused before any
    Storage access. The selected object is downloaded at most once per active
    version and held in a bounded RAM cache, so Range requests and repeated
    Menu opens never download the whole video again.
    """
    key = _active_selection_key(version)
    if not key:
        raise VideoDeliveryError("the requested video version is not the active selection")
    cached = _VIDEO_CACHE.get(version)
    if cached is not None:
        cached["used"] = time.monotonic()
        return cached
    lock = _video_lock(version)
    async with lock:
        key = _active_selection_key(version)
        if not key:
            raise VideoDeliveryError("the requested video version is not the active selection")
        cached = _VIDEO_CACHE.get(version)
        if cached is not None:
            cached["used"] = time.monotonic()
            return cached
        if not storage_available():
            raise VideoDeliveryError("video storage is unavailable", 503)
        # Refuse an oversized stored object from Storage metadata BEFORE pulling
        # its bytes into RAM; a selected object above the inline limit can never
        # be served, so it must not become a large download.
        try:
            listed = await asyncio.to_thread(_list_sync)
            for entry in listed:
                if entry.get("key") == key and int(entry.get("size") or 0) > MAX_VIDEO_BYTES:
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
            raise VideoDeliveryError("the selected video could not be read from storage") from exc
        if not data:
            raise VideoDeliveryError("the selected video was not found in storage")
        if len(data) > MAX_VIDEO_BYTES:
            raise VideoDeliveryError(
                f"the selected video is larger than the {MAX_VIDEO_MB} MB inline limit",
                413,
            )
        try:
            info = await asyncio.to_thread(inspect_video, data, "video/mp4")
        except VideoRejected as exc:
            raise VideoDeliveryError(f"the selected video is not a valid MP4: {exc}") from exc
        thumb = await asyncio.to_thread(_make_thumbnail, info)
        if _active_selection_key(version) != key:
            raise VideoDeliveryError("the selection changed while preparing the video")
        entry = {
            "data": data,
            "info": info,
            "thumb": thumb,
            "used": time.monotonic(),
        }
        _remember_video(version, data, info, thumb)
        return entry


async def prepare_video_delivery(selection=None) -> VideoDelivery:
    """Build the HTTP inline descriptors for the selected video, or raise."""
    if selection is None:
        selection = appearance_media_refs.current_selection()
    base = public_base_url()
    if not base:
        raise VideoDeliveryError(
            "PUBLIC_BASE_URL (https) is not configured for Telegram video fetch",
            503,
        )
    version = token_from_key(selection.key)
    if not version:
        raise VideoDeliveryError("no valid Appearance video is selected")
    entry = await video_delivery_data(version)
    current = appearance_media_refs.current_selection()
    if current.key != selection.key or current.revision != selection.revision:
        raise VideoDeliveryError("the selection changed while preparing the video")
    if not settings_service.appearance_preview_enabled():
        raise VideoDeliveryError("the video preview is disabled")
    info = entry["info"]
    video_url = telegram_video_url(version)
    thumb_url = telegram_video_thumb_url(version)
    if not video_url or not thumb_url:
        raise VideoDeliveryError("the public video URL is unavailable", 503)
    return VideoDelivery(
        video_url=video_url,
        thumb_url=thumb_url,
        width=int(info.width or 0),
        height=int(info.height or 0),
        duration=float(info.duration or 0.0),
        size=len(entry["data"]),
        thumb_size=len(entry["thumb"]),
    )


def note_failure(reason: str, selection_key: str = "") -> None:
    """Record one explicit delivery failure for the Appearance panel."""
    appearance_media_refs.note_failure(reason, selection_key)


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
        start = max(0, total - suffix)
        return start, total - 1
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


async def gallery() -> dict[str, Any]:
    """Stored video gallery plus the current Self-RAM selection (no DB read)."""
    selected_key = appearance_media_refs.current_selection_key()
    state: dict[str, Any] = {
        "items": [],
        "error": "",
        "known": False,
        "max": MAX_GALLERY_VIDEOS,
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
    except Exception as exc:  # noqa: BLE001
        logger.warning("appearance: video gallery listing failed: %s", exc)
        state["error"] = f"{sym.STATE_FAILED} The video gallery could not be read from Storage."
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


async def install_video(
    data: bytes, declared_mime: str = "", filename: str = "",
) -> tuple[bool, str]:
    """Validate, store as a NEW object, then select it (Self RAM first)."""
    if not storage_available():
        return False, f"{sym.STATE_FAILED} {storage_help()}"
    try:
        info = await asyncio.to_thread(inspect_video, data, declared_mime)
    except VideoRejected as exc:
        return False, f"{sym.STATE_FAILED} {exc}."
    if len(info.mime) == 0:  # pragma: no cover - inspect always returns mime
        return False, f"{sym.STATE_FAILED} Unsupported video."

    state = await gallery()
    if not state["known"]:
        return False, (
            f"{sym.STATE_FAILED} The video gallery could not be read, so the "
            "upload was refused and nothing was changed."
        )
    if len(state["items"]) >= MAX_GALLERY_VIDEOS:
        return False, (
            f"{sym.STATE_FAILED} The gallery already holds "
            f"{len(state['items'])}/{MAX_GALLERY_VIDEOS} videos. Delete one "
            "before uploading another."
        )

    key = f"{VIDEOS_PREFIX}/{uuid.uuid4().hex}.mp4"
    try:
        await asyncio.to_thread(_upload_sync, key, data, info.mime)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("appearance: preview video upload failed: %s", exc)
        return False, f"{sym.STATE_FAILED} The upload failed, so nothing was changed."

    try:
        stored = await asyncio.to_thread(_list_sync)
    except asyncio.CancelledError:
        raise
    except Exception:
        stored = []
    if not any(entry["key"] == key for entry in stored):
        await asyncio.to_thread(_delete_sync, key)
        return False, (
            f"{sym.STATE_FAILED} Storage did not confirm the upload, so the "
            "copy was discarded."
        )

    previous_key = appearance_media_refs.current_selection_key()
    if not await appearance_media_refs.select_media(key):
        await asyncio.to_thread(_delete_sync, key)
        return False, (
            f"{sym.STATE_FAILED} The video could not be selected in settings, "
            "so the uploaded copy was discarded."
        )
    if not settings_service.appearance_preview_enabled():
        if not settings_service.set_appearance_preview_enabled(True):
            await appearance_media_refs.select_media(previous_key)
            await asyncio.to_thread(_delete_sync, key)
            return False, (
                f"{sym.STATE_FAILED} The preview could not be enabled, so the "
                "uploaded copy was discarded."
            )
    # The bytes just validated are the active version: reuse them in RAM so the
    # first panel open needs no second Storage download or Telegram upload.
    forget_video_cache()
    token = token_from_key(key)
    if token:
        thumb = await asyncio.to_thread(_make_thumbnail, info)
        _remember_video(token, data, info, thumb)
    return True, (
        f"{sym.OP_SAVE} Video uploaded and selected "
        f"({info.width or '?'}x{info.height or '?'}, {len(stored)}/{MAX_GALLERY_VIDEOS} stored). "
        "Telegram fetches it from the public video URL."
    )


async def select_video(token: str) -> tuple[bool, str]:
    if not storage_available():
        return False, f"{sym.STATE_FAILED} {storage_help()}"
    wanted = _normalize_token(token)
    if not wanted:
        return False, f"{sym.STATE_FAILED} That video reference is not valid, so nothing was changed."
    state = await gallery()
    if not state["known"]:
        return False, f"{sym.STATE_FAILED} The video gallery could not be read, so nothing was changed."
    entry = _find(state, wanted)
    if entry is None:
        return False, (
            f"{sym.STATE_FAILED} That video is no longer in the gallery. "
            "The selection was not changed."
        )
    if entry["key"] == state["selected_key"]:
        return True, f"{sym.OP_SAVE} That video is already selected for the preview."
    if not await appearance_media_refs.select_media(entry["key"]):
        return False, f"{sym.STATE_FAILED} The selection could not be saved, so nothing was changed."
    forget_video_cache()
    if not settings_service.appearance_preview_enabled():
        settings_service.set_appearance_preview_enabled(True)
    return True, f"{sym.OP_SAVE} Preview video selected. Existing videos were kept."


async def clear_video_selection() -> tuple[bool, str]:
    if not appearance_media_refs.current_selection_key():
        return True, f"{sym.SEPARATOR} No video is selected."
    if not await appearance_media_refs.select_media(""):
        return False, f"{sym.STATE_FAILED} The selection could not be cleared, so nothing was changed."
    forget_video_cache()
    return True, (
        f"{sym.OP_DELETE} Selection cleared. Every stored video is still in "
        "the gallery; panels stay text-only until another is selected."
    )


async def delete_video(token: str) -> tuple[bool, str]:
    if not storage_available():
        return False, f"{sym.STATE_FAILED} {storage_help()}"
    wanted = _normalize_token(token)
    if not wanted:
        return False, f"{sym.STATE_FAILED} That video reference is not valid, so nothing was deleted."
    state = await gallery()
    if not state["known"]:
        return False, f"{sym.STATE_FAILED} The video gallery could not be read, so nothing was deleted."
    entry = _find(state, wanted)
    if entry is None:
        return False, f"{sym.STATE_FAILED} That video is no longer in the gallery, so nothing was deleted."
    was_active = entry["key"] == state["selected_key"]
    if was_active:
        if not await appearance_media_refs.select_media(""):
            return False, (
                f"{sym.STATE_FAILED} The selected video could not be cleared, so "
                "the video was not deleted."
            )
    forget_video_cache(token_from_key(entry["key"]))
    removed = await asyncio.to_thread(_delete_sync, entry["key"])
    if not removed:
        if was_active:
            return False, (
                f"{sym.STATE_FAILED} Storage refused the deletion. The video is "
                "no longer selected, but it is still stored; try deleting it again."
            )
        return False, f"{sym.STATE_FAILED} Storage refused the deletion, so the video is still there."
    if was_active:
        return True, (
            f"{sym.OP_DELETE} Preview video deleted. The preview is text-only "
            "until another video is selected."
        )
    return True, f"{sym.OP_DELETE} Video deleted. The selected preview was not changed."


def toggle_video_preview() -> tuple[bool, str]:
    new_value = not settings_service.appearance_preview_enabled()
    if not settings_service.set_appearance_preview_enabled(new_value):
        return False, f"{sym.STATE_FAILED} The preview setting could not be saved."
    return True, (
        f"{sym.OP_SAVE} Video preview is now {'ON' if new_value else 'OFF'}."
    )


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


def _as_video_result(result, caption: str, delivery: VideoDelivery):
    """One Helper-owned HTTP inline video result with the same message keyboard.

    Telegram's raw TL shape for a URL-backed inline video is
    ``InputBotInlineResult(type="video")`` with an ``InputWebDocument`` content
    carrying ``DocumentAttributeVideo`` and a SEPARATE JPEG ``thumb`` document;
    ``InputBotInlineMessageMediaAuto`` carries the panel caption and keyboard so
    all of them belong to the same via-bot message.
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
            size=int(delivery.size or 0),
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
            size=int(delivery.thumb_size or 0),
            mime_type="image/jpeg",
            attributes=[],
        ),
        send_message=types.InputBotInlineMessageMediaAuto(
            message=caption,
            reply_markup=markup,
        ),
    )


def contains_video_result(results: list) -> bool:
    return any(getattr(result, "type", "") == "video" for result in results or [])


def record_panel_delivery(
    chat_id: int, msg_id: int, panel_id: str, extra: str = "",
) -> None:
    """Record what the newly created message really carries."""
    state = _BUILT.get(panel_id) if is_eligible(panel_id) and not extra else None
    if state is None:
        mode, key = "text", ""
    else:
        mode, key = state
    appearance_media_refs.record_panel_delivery(
        chat_id, msg_id, mode, key, panel_id=panel_id, extra=extra,
    )


def last_built_delivery(panel_id: str) -> tuple[str, str] | None:
    return _BUILT.get(panel_id)


def needs_replacement(
    chat_id: int, msg_id: int, panel_id: str, extra: str = "",
) -> bool:
    """Whether this existing panel message cannot become the desired mode."""
    existing = appearance_media_refs.get_panel_delivery(chat_id, msg_id)
    if preview_requested(panel_id, extra):
        key = appearance_media_refs.current_selection_key()
        if existing is None:
            return True
        if existing.mode == "failed" and existing.selection_key == key:
            return False
        return not (existing.mode == "video" and existing.selection_key == key)
    if existing is None:
        return False
    return existing.mode == "video"


def reset_delivery_state() -> None:
    _BUILT.clear()
    forget_video_cache()
