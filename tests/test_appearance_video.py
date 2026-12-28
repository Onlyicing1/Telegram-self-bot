"""Appearance video preview — HTTP inline-media regression suite.

These tests drive the REAL panel/inline/lifecycle path with recording fakes
whose shapes mirror Telethon 1.43.0, and the REAL FastAPI app through an HTTP
ASGI test client:

* Telegram's raw inline video shape is
  ``InputBotInlineResult(type="video")`` with an ``InputWebDocument`` content
  carrying ``DocumentAttributeVideo`` and a separate JPEG ``thumb`` document.
* ``InputBotInlineMessageMediaAuto`` carries the panel caption and keyboard on
  that SAME Helper-owned message.
* Video bytes are fetched by Telegram from the public versioned Render URL.
  There is no ``messages.UploadMediaRequest``, no ``InputPeerEmpty`` upload,
  no Telegram document reference, no Saved Messages path, and no separate
  video message.
* A via-bot inline message is edited only by the Helper Bot through
  ``messages.editInlineBotMessage``; the Self-Bot never calls
  ``edit_message(chat_id, msg_id, ...)`` on it.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace

import httpx
import pytest
from telethon import errors, types

from backend.bot.handlers import appearance, misc
from backend.db import client as db_client
from backend.helper import inline_engine, panel_edit, panels
from backend.helper import lifecycle as lifecycle_mod
from backend.helper.inline_sender import send_inline_panel
from backend.helper.panel_render import render
from backend.services import (
    appearance_media_refs,
    appearance_service,
    panel_settings_repository,
    settings_service,
)

OWNER = 7770001
CHAT = -1001234567890
PANEL_MSG = 500
HELPER_ID = 424242
PUBLIC_BASE = "https://lifeos.example"


# ── fixtures / fakes ────────────────────────────────────────────────────────

class _Bucket:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.fail_download = False
        self.downloads = 0
        self.uploads = 0

    def upload(self, path, file, options=None):
        self.uploads += 1
        self.objects[path] = bytes(file)

    def remove(self, paths):
        for path in paths:
            self.objects.pop(path, None)

    def download(self, path):
        self.downloads += 1
        if self.fail_download:
            raise RuntimeError("storage offline")
        return self.objects[path]

    def list(self, path=None, options=None):
        prefix = f"{path.rstrip('/')}/" if path else ""
        out = []
        for key in sorted(self.objects):
            if not key.startswith(prefix):
                continue
            name = key[len(prefix):]
            if "/" in name:
                continue
            out.append({
                "name": name,
                "created_at": "2026-01-01T00:00:00Z",
                "metadata": {"size": len(self.objects[key])},
            })
        return out


class _Storage:
    def __init__(self, bucket):
        self.bucket = bucket

    def from_(self, _bucket):
        return self.bucket


class _DB:
    def __init__(self, bucket):
        self.storage = _Storage(bucket)


def _video_bytes() -> bytes:
    """A tiny structurally valid MP4 (ftyp + moov/mvhd + trak/tkhd)."""
    def box(kind: bytes, payload: bytes) -> bytes:
        return (len(payload) + 8).to_bytes(4, "big") + kind + payload

    ftyp = box(b"ftyp", b"isom" + (0x200).to_bytes(4, "big") + b"isommp41")
    mvhd = bytearray(100)
    mvhd[0] = 0  # version 0
    mvhd[12:16] = (1000).to_bytes(4, "big")  # timescale
    mvhd[16:20] = (3000).to_bytes(4, "big")  # duration = 3s
    tkhd = bytearray(84)
    tkhd[0] = 0
    tkhd[76:80] = (320 << 16).to_bytes(4, "big")
    tkhd[80:84] = (240 << 16).to_bytes(4, "big")
    trak = box(b"trak", box(b"tkhd", bytes(tkhd)))
    moov = box(b"moov", box(b"mvhd", bytes(mvhd)) + trak)
    return ftyp + moov


class _RecordingHelper:
    """Helper Bot client: inline answer + Helper-only edit; never uploads."""

    def __init__(self, *, bot_id: int = HELPER_ID):
        self.bot_id = bot_id
        self.handlers: dict[str, object] = {}
        self._handler_lists: dict[str, list] = {}
        self.requests: list = []
        self.uploaded: list[dict] = []
        self.edits: list[dict] = []
        self.sent_messages: list = []
        self.sent_files: list = []
        self.forwarded: list = []

    def on(self, builder):
        def decorator(func):
            name = type(builder).__name__
            self.handlers[name] = func
            self._handler_lists.setdefault(name, []).append(func)
            return func

        return decorator

    async def upload_file(self, *args, **kwargs):
        self.uploaded.append({"args": args, "kwargs": kwargs})
        raise AssertionError("Helper must not upload Telegram media for HTTP video")

    async def __call__(self, request):
        self.requests.append(request)
        if isinstance(request, types.UploadMediaRequest) if hasattr(types, "UploadMediaRequest") else False:
            raise AssertionError("uploadMedia is forbidden")
        raise AssertionError(f"unexpected Helper request {type(request).__name__}")

    async def edit_message(self, entity, message=None, text=None, *, buttons=None, **kwargs):
        self.edits.append({
            "entity": entity,
            "text": text,
            "buttons": buttons,
        })
        return True

    async def send_message(self, *args, **kwargs):
        self.sent_messages.append((args, kwargs))
        raise AssertionError("Helper must not send a separate panel message")

    async def send_file(self, *args, **kwargs):
        self.sent_files.append((args, kwargs))
        raise AssertionError("Helper must not send a separate video message")

    async def forward_messages(self, *args, **kwargs):
        self.forwarded.append((args, kwargs))
        raise AssertionError("Helper must not forward media")


@dataclass
class _StoredResult:
    raw: object
    bridge: "TelegramBridge"

    @property
    def result(self):
        return self.raw

    async def click(self, chat_id):
        self.bridge.clicks.append({"chat_id": chat_id, "result": self.raw})
        msg_id = PANEL_MSG + len(self.bridge.clicks) - 1
        inline_engine.handle_bot_inline_send(
            types.UpdateBotInlineSend(
                user_id=OWNER,
                query=self.bridge.last_query,
                id=str(getattr(self.raw, "id", "0")),
                msg_id=types.InputBotInlineMessageID64(
                    dc_id=2, owner_id=OWNER, id=msg_id, access_hash=77,
                ),
            ),
            owner_id=OWNER,
        )
        return SimpleNamespace(
            id=msg_id,
            chat_id=chat_id,
            via_bot_id=self.bridge.helper.bot_id,
        )


class TelegramBridge:
    """A realistic two-sided Telegram recorder for inline query + send."""

    def __init__(self, helper_client: _RecordingHelper):
        self.helper = helper_client
        self.answered: list = []
        self.clicks: list = []
        self.last_query = ""
        self.inline_events: list = []

    def install(self, helper_client: _RecordingHelper):
        self.helper = helper_client
        inline_engine.set_helper_client_ref(helper_client)
        inline_engine.set_helper_username("helper_lo_bot")
        inline_engine.set_helper_id(helper_client.bot_id)
        inline_engine.set_owner_id(OWNER)

        misc.register(helper_client, OWNER)
        inline_engine.register_inline_handler(helper_client, OWNER)
        self._inline_router = helper_client.handlers["InlineQuery"]
        self._raw_handler = helper_client.handlers.get("Raw")
        return self

    async def inline_query(self, username, query, entity=None):
        self.last_query = query
        self.answered = []
        event = SimpleNamespace(
            text=query,
            sender_id=OWNER,
            answer=self._answer,
        )
        self.inline_events.append(event)
        await self._inline_router(event)
        return [_StoredResult(raw, self) for raw in self.answered]

    async def _answer(self, results):
        self.answered = list(results)
        return True

    async def handle_update(self, update):
        if self._raw_handler is not None:
            await self._raw_handler(update)
        return inline_engine.handle_bot_inline_send(update, owner_id=OWNER)


class _RecordingSelf:
    """Self-Bot client: inline click only; forbidden edits/uploads/Saved paths."""

    def __init__(self, bridge: TelegramBridge):
        self.bridge = bridge
        self.edit_calls: list = []
        self.delete_calls: list = []
        self.upload_requests: list = []
        self.sent_messages: list = []
        self.sent_files: list = []
        self.forwarded: list = []
        self.query_calls: int = 0

    async def inline_query(self, username, query, entity=None):
        self.query_calls += 1
        return await self.bridge.inline_query(username, query, entity=entity)

    async def __call__(self, request):
        self.upload_requests.append(request)
        raise AssertionError(f"unexpected Self request {type(request).__name__}")

    async def edit_message(self, *args, **kwargs):
        self.edit_calls.append((args, kwargs))
        raise AssertionError("Self-Bot must never edit a Helper-owned panel")

    async def delete_messages(self, chat_id, ids):
        self.delete_calls.append((chat_id, list(ids)))
        return []

    async def send_message(self, *args, **kwargs):
        self.sent_messages.append((args, kwargs))
        raise AssertionError("Self-Bot must not send a media message")

    async def send_file(self, *args, **kwargs):
        self.sent_files.append((args, kwargs))
        raise AssertionError("Self-Bot must not use Saved Messages/media file")

    async def forward_messages(self, *args, **kwargs):
        self.forwarded.append((args, kwargs))
        raise AssertionError("Self-Bot must not forward media")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    settings_service._cache = dict(settings_service._DEFAULTS)
    settings_service._cache["appearance_page_overrides"] = {}
    settings_service._loaded = True
    appearance_media_refs.reset_for_tests()
    appearance_service.reset_delivery_state()
    panel_edit.reset_panel_operations()
    inline_engine.set_self_client(None)
    inline_engine.set_owner_id(0)
    inline_engine.set_helper_username("")
    inline_engine.set_helper_id(0)
    inline_engine._inline_send_waiters.clear()
    inline_engine._last_answers.clear()
    lifecycle_mod._lifecycle = None
    for name in (
        "APPEARANCE_MEDIA_BUCKET",
        "ARCHIVE_MEDIA_BUCKET",
        "PUBLIC_BASE_URL",
        "RENDER_EXTERNAL_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    bucket = _Bucket()
    monkeypatch.setattr(db_client, "get_db", lambda: _DB(bucket))
    monkeypatch.setenv("APPEARANCE_MEDIA_BUCKET", "appearance-assets")
    monkeypatch.setenv("PUBLIC_BASE_URL", PUBLIC_BASE)

    # Real repository semantics over an in-memory row.
    row: dict = {}
    counts = {"load": 0, "update": 0}
    writes: list[tuple[str, object]] = []

    def _load():
        counts["load"] += 1
        return dict(row) if row else None

    def _update(field, value):
        counts["update"] += 1
        writes.append((field, value))
        row[field] = value
        return True

    monkeypatch.setattr(panel_settings_repository, "load", _load)
    monkeypatch.setattr(panel_settings_repository, "update_field", _update)
    yield SimpleNamespace(
        bucket=bucket, row=row, counts=counts, writes=writes,
        monkeypatch=monkeypatch,
    )
    settings_service._cache = dict(settings_service._DEFAULTS)
    settings_service._cache["appearance_page_overrides"] = {}
    appearance_media_refs.reset_for_tests()
    appearance_service.reset_delivery_state()
    inline_engine.set_self_client(None)
    inline_engine.set_owner_id(0)
    inline_engine._inline_send_waiters.clear()
    lifecycle_mod._lifecycle = None


def _wire(monkeypatch, helper=None):
    helper = helper or _RecordingHelper()
    bridge = TelegramBridge(helper).install(helper)
    self_client = _RecordingSelf(bridge)
    inline_engine.set_self_client(self_client)
    monkeypatch.setattr("backend.helper.client.get_client", lambda: helper)
    from backend.helper import lifecycle as lifecycle_module

    lifecycle_module.get_lifecycle().configure(self_client, OWNER)
    return helper, bridge, self_client


async def _select_video(_store, *, enable=True, data=None):
    ok, notice = await appearance_service.install_video(
        data if data is not None else _video_bytes(), "video/mp4",
    )
    assert ok is True, notice
    if enable:
        assert settings_service.set_appearance_preview_enabled(True) is True
    key = appearance_media_refs.current_selection_key()
    assert key
    return key


def _keyboard_data(markup) -> list[str]:
    assert isinstance(markup, types.ReplyInlineMarkup)
    out = []
    for row in markup.rows:
        for button in row.buttons:
            data = getattr(button, "data", b"")
            out.append(data.decode() if isinstance(data, bytes) else str(data))
    return out


async def _http(method: str, path: str, headers: dict | None = None):
    from backend.web import app as web_app

    transport = httpx.ASGITransport(app=web_app.app)
    async with httpx.AsyncClient(
        transport=transport, base_url=PUBLIC_BASE,
    ) as client:
        return await client.request(method, path, headers=headers or {})


def _urls(key: str) -> tuple[str, str]:
    token = appearance_service.token_from_key(key)
    return (
        f"/appearance/video/{token}/file.mp4",
        f"/appearance/video/{token}/thumb.jpg",
    )


# ── 1. startup / RAM / persistence ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_startup_restores_persisted_selection_into_self_ram_without_reads(_fresh):
    key = "appearance/video/" + "a" * 32 + ".mp4"
    _fresh.row["appearance_preview_image_key"] = key
    settings_service._loaded = False
    settings_service._cache = {}

    settings_service.load_all()          # the ONE startup DB read
    assert _fresh.counts["load"] == 1
    appearance_media_refs.restore_selection_at_startup()

    assert appearance_media_refs.current_selection_key() == key
    for _ in range(5):
        appearance_service.preview_status()
        appearance_media_refs.current_selection_key()
        misc._build_menu_buttons()
    assert _fresh.counts["load"] == 1


@pytest.mark.asyncio
async def test_selection_updates_ram_immediately_and_persists_newest_only(_fresh, monkeypatch):
    old_key = "appearance/video/" + "1" * 32 + ".mp4"
    new_key = "appearance/video/" + "2" * 32 + ".mp4"
    _fresh.row["appearance_preview_image_key"] = old_key
    appearance_media_refs.restore_selection_at_startup()
    seen_after_ram: list[str] = []
    original_setter = settings_service.set_appearance_preview_image_key

    def observing_setter(value):
        seen_after_ram.append(appearance_media_refs.current_selection_key())
        return original_setter(value)

    monkeypatch.setattr(settings_service, "set_appearance_preview_image_key", observing_setter)
    ok = await appearance_media_refs.select_media(new_key)
    assert ok is True
    assert seen_after_ram == [new_key]
    assert appearance_media_refs.current_selection_key() == new_key
    assert _fresh.row["appearance_preview_image_key"] == new_key


@pytest.mark.asyncio
async def test_concurrent_selection_changes_never_persist_an_older_key(_fresh):
    keys = ["appearance/video/" + c * 32 + ".mp4" for c in ("a", "b", "c")]
    tasks = [asyncio.create_task(appearance_media_refs.select_media(k)) for k in keys]
    results = await asyncio.gather(*tasks)

    assert all(results)
    assert appearance_media_refs.current_selection_key() == keys[-1]
    assert _fresh.row["appearance_preview_image_key"] == keys[-1]
    final_writes = [v for f, v in _fresh.writes if f == "appearance_preview_image_key"]
    assert final_writes[-1] == keys[-1]


@pytest.mark.asyncio
async def test_install_selects_and_enables_and_clear_removes_media(_fresh):
    key = await _select_video(_fresh)
    assert appearance_media_refs.current_selection_key() == key
    assert _fresh.row["appearance_preview_image_key"] == key
    assert settings_service.appearance_preview_enabled() is True

    ok, notice = await appearance_service.clear_video_selection()
    assert ok is True and "cleared" in notice
    assert appearance_media_refs.current_selection_key() == ""
    assert _fresh.row["appearance_preview_image_key"] == ""


def test_settings_rejects_arbitrary_storage_objects():
    assert settings_service.set_appearance_preview_image_key(
        "appearance/video/" + "a" * 32 + ".mp4"
    ) is True
    assert settings_service.set_appearance_preview_image_key("archive/secret.bin") is False
    assert settings_service.set_appearance_preview_image_key("appearance/preview/" + "a" * 32 + ".png") is False
    assert settings_service.appearance_preview_image_key() == "appearance/video/" + "a" * 32 + ".mp4"


# ── 2. Render HTTP endpoint: bytes, headers, HEAD and Range ─────────────────

@pytest.mark.asyncio
async def test_render_endpoint_serves_selected_mp4_and_thumbnail_headers(_fresh):
    key = await _select_video(_fresh)
    data = _fresh.bucket.objects[key]
    video_path, thumb_path = _urls(key)

    response = await _http("GET", video_path)
    assert response.status_code == 200
    assert response.content == data
    assert response.headers["content-type"] == "video/mp4"
    assert response.headers["content-length"] == str(len(data))
    assert response.headers["accept-ranges"] == "bytes"
    assert "immutable" in response.headers["cache-control"]
    assert response.headers["x-content-type-options"] == "nosniff"

    thumb = await _http("GET", thumb_path)
    assert thumb.status_code == 200
    assert thumb.headers["content-type"] == "image/jpeg"
    assert thumb.content.startswith(b"\xff\xd8")
    assert len(thumb.content) == int(thumb.headers["content-length"])
    assert "VIDEO" not in thumb.text.upper()


@pytest.mark.asyncio
async def test_render_endpoint_head_and_range_requests_work(_fresh):
    key = await _select_video(_fresh)
    data = _fresh.bucket.objects[key]
    video_path, _ = _urls(key)

    head = await _http("HEAD", video_path)
    assert head.status_code == 200
    assert head.content == b""
    assert head.headers["content-type"] == "video/mp4"
    assert head.headers["content-length"] == str(len(data))
    assert head.headers["accept-ranges"] == "bytes"

    closed = await _http("GET", video_path, {"Range": "bytes=0-9"})
    assert closed.status_code == 206
    assert closed.content == data[:10]
    assert closed.headers["content-range"] == f"bytes 0-9/{len(data)}"
    assert closed.headers["content-length"] == "10"

    open_end = await _http("GET", video_path, {"Range": "bytes=10-"})
    assert open_end.status_code == 206
    assert open_end.content == data[10:]
    assert open_end.headers["content-range"] == f"bytes 10-{len(data) - 1}/{len(data)}"

    suffix = await _http("GET", video_path, {"Range": "bytes=-5"})
    assert suffix.status_code == 206
    assert suffix.content == data[-5:]
    assert suffix.headers["content-range"] == f"bytes {len(data) - 5}-{len(data) - 1}/{len(data)}"

    malformed = await _http("GET", video_path, {"Range": "bytes=999999-"})
    assert malformed.status_code == 416
    assert malformed.headers["content-range"] == f"bytes */{len(data)}"
    assert malformed.content != data

    multi = await _http("GET", video_path, {"Range": "bytes=0-1,3-4"})
    assert multi.status_code == 416
    bad_unit = await _http("GET", video_path, {"Range": "items=0-1"})
    assert bad_unit.status_code == 416


@pytest.mark.asyncio
async def test_render_endpoint_rejects_invalid_stale_disabled_and_oversized(_fresh, monkeypatch):
    key = await _select_video(_fresh)
    video_path, thumb_path = _urls(key)
    data = _fresh.bucket.objects[key]

    # Unknown/invalid versions never address an arbitrary Storage object.
    for path in (
        "/appearance/video/" + "f" * 32 + "/file.mp4",
        "/appearance/video/not-a-token/file.mp4",
        "/appearance/video/../../etc/passwd/file.mp4",
    ):
        response = await _http("GET", path)
        assert response.status_code in (404, 422)
        assert response.content != data

    # Disabled preview: even the selected URL is not active.
    settings_service.set_appearance_preview_enabled(False)
    assert (await _http("GET", video_path)).status_code == 404
    assert (await _http("GET", thumb_path)).status_code == 404
    settings_service.set_appearance_preview_enabled(True)
    assert (await _http("GET", video_path)).status_code == 200

    # Oversized stored object fails safely before bytes are served.
    appearance_service.forget_video_cache()
    monkeypatch.setattr(appearance_service, "MAX_VIDEO_BYTES", len(data) - 1)
    response = await _http("GET", video_path)
    assert response.status_code == 413
    assert response.content != data
    monkeypatch.setattr(appearance_service, "MAX_VIDEO_BYTES", 20 * 1024 * 1024)

    # Changing the selection invalidates the old version.
    old_path = video_path
    await _select_video(_fresh, data=data)
    new_key = appearance_media_refs.current_selection_key()
    assert new_key != key
    assert (await _http("GET", old_path)).status_code == 404
    assert (await _http("GET", _urls(new_key)[0])).status_code == 200


@pytest.mark.asyncio
async def test_upload_oversized_video_is_rejected_without_storage_write(_fresh, monkeypatch):
    data = _video_bytes()
    monkeypatch.setattr(appearance_service, "MAX_VIDEO_BYTES", len(data) - 1)
    ok, notice = await appearance_service.install_video(data, "video/mp4")
    assert ok is False
    assert "larger" in notice
    assert _fresh.bucket.uploads == 0
    assert _fresh.bucket.objects == {}


# ── 3. Helper inline video result / ownership / reuse ───────────────────────

@pytest.mark.asyncio
async def test_helper_creates_same_message_http_video_panel_with_keyboard(_fresh, monkeypatch):
    key = await _select_video(_fresh)
    helper, bridge, self_client = _wire(monkeypatch)
    downloads_before = _fresh.bucket.downloads

    ok = await send_inline_panel(self_client, CHAT, "menu")
    assert ok is True

    # The inline result is Telegram's HTTP video shape, not an uploaded document.
    assert len(bridge.inline_events) == 1
    assert len(bridge.answered) == 1
    result = bridge.answered[0]
    assert isinstance(result, types.InputBotInlineResult)
    assert result.type == "video"
    assert not hasattr(result, "document")
    assert isinstance(result.content, types.InputWebDocument)
    assert isinstance(result.thumb, types.InputWebDocument)

    token = appearance_service.token_from_key(key)
    expected_video = f"{PUBLIC_BASE}/appearance/video/{token}/file.mp4"
    expected_thumb = f"{PUBLIC_BASE}/appearance/video/{token}/thumb.jpg"
    assert result.content.url == expected_video
    assert result.content.mime_type == "video/mp4"
    assert result.content.size == len(_fresh.bucket.objects[key])
    assert result.thumb.url == expected_thumb
    assert result.thumb.mime_type == "image/jpeg"
    assert result.thumb.attributes == []
    video_attrs = result.content.attributes
    assert len(video_attrs) == 1
    attr = video_attrs[0]
    assert isinstance(attr, types.DocumentAttributeVideo)
    assert attr.w == 320 and attr.h == 240
    assert abs(attr.duration - 3.0) < 0.01
    assert attr.supports_streaming is True

    sent = result.send_message
    assert isinstance(sent, types.InputBotInlineMessageMediaAuto)
    assert "LifeOS" in sent.message
    assert expected_video not in sent.message
    assert expected_thumb not in sent.message
    assert "https://" not in sent.message
    keyboard = _keyboard_data(sent.reply_markup)
    assert "panel:save" in keyboard and "panel:appearance" in keyboard

    # Same originating chat, Helper attribution, and no direct Telegram upload.
    assert len(bridge.clicks) == 1
    assert bridge.clicks[0]["chat_id"] == CHAT
    assert bridge.clicks[0]["result"] is result
    session = lifecycle_mod.get_lifecycle().sessions.get(CHAT, PANEL_MSG)
    assert session is not None and session.inline_message_id
    assigned = appearance_media_refs.get_panel_delivery(CHAT, PANEL_MSG)
    assert assigned is not None and assigned.mode == "video"
    assert assigned.selection_key == key
    assert helper.uploaded == [] and helper.requests == [] and helper.sent_files == []
    assert self_client.edit_calls == [] and self_client.upload_requests == []
    assert self_client.sent_files == [] and self_client.sent_messages == []
    assert self_client.forwarded == [] and helper.forwarded == []
    # One Storage fetch prepared the selected bytes; later HTTP fetches use RAM.
    assert _fresh.bucket.downloads - downloads_before <= 1
    assert appearance_service.cached_video_bytes() >= len(_fresh.bucket.objects[key])


@pytest.mark.asyncio
async def test_repeated_menu_and_category_opens_reuse_panel_without_upload_or_new_message(
    _fresh, monkeypatch,
):
    await _select_video(_fresh)
    helper, bridge, self_client = _wire(monkeypatch)
    await send_inline_panel(self_client, CHAT, "menu")
    clicks_before = len(bridge.clicks)
    downloads_before = _fresh.bucket.downloads
    assert clicks_before == 1
    assert helper.uploaded == []

    # Repeated Menu: same panel message reused via Helper inline edit.
    assert await send_inline_panel(self_client, CHAT, "menu") is True
    assert len(bridge.clicks) == clicks_before
    assert helper.edits
    assert isinstance(
        helper.edits[-1]["entity"],
        (types.InputBotInlineMessageID, types.InputBotInlineMessageID64),
    )
    assert helper.edits[-1]["buttons"]
    assert self_client.edit_calls == []
    assert _fresh.bucket.uploads == 1
    assert _fresh.bucket.downloads == downloads_before
    assert helper.uploaded == []

    # Another main category: same video panel reused and its caption edited;
    # category navigation never removes the selected video from the main panel.
    assert appearance_service.needs_replacement(CHAT, PANEL_MSG, "profile", "") is False
    assert await send_inline_panel(self_client, CHAT, "profile") is True
    assert len(bridge.clicks) == clicks_before
    assert helper.edits[-1]["text"].find("Profile") >= 0 or "People" in helper.edits[-1]["text"]
    assert self_client.edit_calls == []
    assert _fresh.bucket.uploads == 1
    assert _fresh.bucket.downloads == downloads_before
    # Repeated HTTP reads of the URL come from the RAM cache, not Storage.
    video_path, thumb_path = _urls(appearance_media_refs.current_selection_key())
    assert (await _http("GET", video_path)).status_code == 200
    assert (await _http("HEAD", video_path)).status_code == 200
    assert (await _http("GET", thumb_path)).status_code == 200
    assert _fresh.bucket.downloads == downloads_before


@pytest.mark.asyncio
async def test_category_independence_and_main_page_scoping(_fresh, monkeypatch):
    key = await _select_video(_fresh)
    helper, bridge, self_client = _wire(monkeypatch)
    from backend.helper.panel_registry import register_panel, get_panel_title

    for page_id in appearance_service.MAIN_PAGE_IDS:
        title = get_panel_title(page_id) or appearance_service.default_title(page_id)
        base = [render(title, "body", [])]
        built = await appearance_service.apply_to_inline_results(page_id, "", base)
        assert isinstance(built[0], types.InputBotInlineResult), page_id
        assert built[0].type == "video"
        assert isinstance(built[0].send_message, types.InputBotInlineMessageMediaAuto)
        assert built[0].send_message.reply_markup is not None
        assert appearance_service.token_from_key(key) in built[0].content.url
        assert appearance_service.token_from_key(key) in built[0].thumb.url

    # Non-eligible panels and subviews/operational results stay text-only.
    for page_id, extra in (("appearance_video", ""), ("menu", "sub"), ("del", "q:25")):
        base = [render("X", "body", [])]
        built = await appearance_service.apply_to_inline_results(page_id, extra, base)
        assert isinstance(built[0].send_message, types.InputBotInlineMessageText)
        assert getattr(built[0], "content", None) is None
        assert getattr(built[0], "thumb", None) is None
    assert helper.uploaded == []


@pytest.mark.asyncio
async def test_restart_restores_selection_and_rebuilds_http_result_without_upload_or_saved(
    _fresh, monkeypatch,
):
    key = await _select_video(_fresh)
    helper1, bridge1, self1 = _wire(monkeypatch)
    assert await send_inline_panel(self1, CHAT, "menu") is True

    # Simulate a process restart: RAM caches gone, durable settings row stays.
    appearance_media_refs.reset_for_tests()
    appearance_service.reset_delivery_state()
    lifecycle_mod._lifecycle = None
    settings_service._cache = dict(settings_service._DEFAULTS)
    settings_service._cache["appearance_page_overrides"] = {}
    settings_service._cache["appearance_preview_image_key"] = _fresh.row[
        "appearance_preview_image_key"
    ]
    settings_service._cache["appearance_preview_enabled"] = _fresh.row[
        "appearance_preview_enabled"
    ]
    settings_service._loaded = True
    appearance_media_refs.restore_selection_at_startup()
    assert appearance_media_refs.current_selection_key() == key

    helper2 = _RecordingHelper()
    bridge2 = TelegramBridge(helper2).install(helper2)
    self2 = _RecordingSelf(bridge2)
    inline_engine.set_self_client(self2)
    monkeypatch.setattr("backend.helper.client.get_client", lambda: helper2)
    lifecycle_mod.get_lifecycle().configure(self2, OWNER)

    assert await send_inline_panel(self2, CHAT, "menu") is True
    result = bridge2.answered[0]
    assert isinstance(result, types.InputBotInlineResult)
    assert result.type == "video"
    token = appearance_service.token_from_key(key)
    assert result.content.url == f"{PUBLIC_BASE}/appearance/video/{token}/file.mp4"
    assert result.thumb.url == f"{PUBLIC_BASE}/appearance/video/{token}/thumb.jpg"
    assert helper2.uploaded == [] and helper2.sent_files == []
    assert self1.sent_files == [] and self2.sent_files == []
    assert self1.sent_messages == [] and self2.sent_messages == []
    assert self1.forwarded == [] and self2.forwarded == []


# ── 4. selection replacement + explicit failure + stale prevention ──────────

@pytest.mark.asyncio
async def test_selection_change_replaces_panel_with_new_video_url_not_stale_key(_fresh, monkeypatch):
    key_a = await _select_video(_fresh)
    helper, bridge, self_client = _wire(monkeypatch)
    assert await send_inline_panel(self_client, CHAT, "menu") is True
    first_url = bridge.answered[0].content.url
    first_thumb = bridge.answered[0].thumb.url
    token_a = appearance_service.token_from_key(key_a)
    assert token_a in first_url and token_a in first_thumb

    ok, notice = await appearance_service.install_video(_video_bytes(), "video/mp4")
    assert ok is True, notice
    key_b = appearance_media_refs.current_selection_key()
    assert key_b and key_b != key_a
    assert _fresh.row["appearance_preview_image_key"] == key_b

    # The old version is immediately invalid; next panel replaces create-first.
    assert await send_inline_panel(self_client, CHAT, "menu") is True
    assert len(bridge.clicks) == 2
    token_b = appearance_service.token_from_key(key_b)
    new_msg = PANEL_MSG + 1
    assert lifecycle_mod.get_lifecycle().sessions.get(CHAT, PANEL_MSG) is None
    new_session = lifecycle_mod.get_lifecycle().sessions.get(CHAT, new_msg)
    assert new_session is not None and new_session.inline_message_id
    new_delivery = appearance_media_refs.get_panel_delivery(CHAT, new_msg)
    assert new_delivery is not None and new_delivery.selection_key == key_b
    assert appearance_media_refs.get_panel_delivery(CHAT, PANEL_MSG) is None
    assert self_client.delete_calls[-1] == (CHAT, [PANEL_MSG])
    result = bridge.answered[0]
    assert isinstance(result, types.InputBotInlineResult)
    assert result.type == "video"
    assert token_b in result.content.url and token_a not in result.content.url
    assert token_b in result.thumb.url and token_a not in result.thumb.url
    assert _keyboard_data(result.send_message.reply_markup)
    assert self_client.edit_calls == []
    assert helper.uploaded == []
    assert (await _http("GET", _urls(key_a)[0])).status_code == 404
    assert (await _http("GET", _urls(key_b)[0])).status_code == 200

    # Repeated Menu after replacement reuses, with no third message/upload.
    assert await send_inline_panel(self_client, CHAT, "menu") is True
    assert len(bridge.clicks) == 2
    assert _fresh.bucket.uploads == 2
    assert helper.uploaded == []


@pytest.mark.asyncio
async def test_failed_video_preparation_is_reported_explicitly_and_never_stale(_fresh, monkeypatch):
    key = await _select_video(_fresh)
    helper, bridge, self_client = _wire(monkeypatch)
    appearance_service.forget_video_cache()
    _fresh.bucket.fail_download = True

    ok = await send_inline_panel(self_client, CHAT, "menu")
    assert ok is True  # the panel exists, but its failure is explicit
    result = bridge.answered[0]
    assert isinstance(result.send_message, types.InputBotInlineMessageText)
    assert result.type == "article"
    assert "Video preview failed:" in result.send_message.message
    assert "could not be read" in result.send_message.message
    assert "https://" not in result.send_message.message
    assert getattr(result, "content", None) is None
    assert getattr(result, "thumb", None) is None
    assert appearance_media_refs.last_failure()["reason"]
    delivery = appearance_media_refs.get_panel_delivery(CHAT, PANEL_MSG)
    assert delivery is not None and delivery.mode == "failed"
    assert delivery.selection_key == key
    assert helper.uploaded == [] and self_client.sent_files == []
    assert (await _http("GET", _urls(key)[0])).status_code == 404


@pytest.mark.asyncio
async def test_answer_rejecting_video_result_falls_back_to_explicit_text_failure(_fresh, monkeypatch):
    await _select_video(_fresh)
    helper, bridge, self_client = _wire(monkeypatch)
    calls = {"n": 0}
    delivered: list = []

    async def rejecting_answer(results):
        results = list(results)
        calls["n"] += 1
        if isinstance(results[0].send_message, types.InputBotInlineMessageMediaAuto):
            raise errors.MediaInvalidError(request=None)
        delivered.append(results)
        return True

    event = SimpleNamespace(text="menu", sender_id=OWNER, answer=rejecting_answer)
    await bridge._inline_router(event)
    assert calls["n"] == 2  # one media answer rejected, one explicit text fallback
    assert len(delivered) == 1
    fallback = delivered[0][0]
    assert isinstance(fallback.send_message, types.InputBotInlineMessageText)
    assert "Video preview failed:" in fallback.send_message.message
    assert "https://" not in fallback.send_message.message
    assert appearance_media_refs.last_failure()["reason"]
    assert helper.uploaded == []
    assert inline_engine.last_inline_answer("menu")["ok"] is False


@pytest.mark.asyncio
async def test_prepare_refuses_stale_selection_after_concurrent_change(_fresh):
    key_a = await _select_video(_fresh)
    selection = appearance_media_refs.current_selection()
    key_b = "appearance/video/" + "b" * 32 + ".mp4"
    ok = await appearance_media_refs.select_media(key_b)
    assert ok is True
    with pytest.raises(appearance_service.VideoDeliveryError):
        await appearance_service.prepare_video_delivery(selection)
    # The stale key is never served.
    assert (await _http("GET", _urls(key_a)[0])).status_code == 404


@pytest.mark.asyncio
async def test_missing_public_base_url_is_explicit_failure_not_link(_fresh, monkeypatch):
    await _select_video(_fresh)
    monkeypatch.delenv("PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("RENDER_EXTERNAL_URL", raising=False)
    helper, bridge, self_client = _wire(monkeypatch)
    assert await send_inline_panel(self_client, CHAT, "menu") is True
    result = bridge.answered[0]
    assert isinstance(result.send_message, types.InputBotInlineMessageText)
    assert "Video preview failed:" in result.send_message.message
    assert "PUBLIC_BASE_URL" in result.send_message.message
    assert getattr(result, "content", None) is None
    assert result.send_message.no_webpage is True


@pytest.mark.asyncio
async def test_http_policy_insecure_base_url_disables_video_delivery(_fresh, monkeypatch):
    await _select_video(_fresh)
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://insecure.example")
    assert appearance_service.telegram_video_url() == ""
    assert appearance_service.public_base_url() == ""
    helper, bridge, self_client = _wire(monkeypatch)
    await send_inline_panel(self_client, CHAT, "menu")
    result = bridge.answered[0]
    assert isinstance(result.send_message, types.InputBotInlineMessageText)
    assert "Video preview failed:" in result.send_message.message


# ── 5. lifecycle / callbacks / ownership ────────────────────────────────────

@pytest.mark.asyncio
async def test_close_and_edits_use_helper_inline_identity_only(_fresh, monkeypatch):
    await _select_video(_fresh)
    helper, bridge, self_client = _wire(monkeypatch)
    await send_inline_panel(self_client, CHAT, "menu")
    manager = lifecycle_mod.get_lifecycle()
    session = manager.sessions.get(CHAT, PANEL_MSG)
    assert session is not None and session.inline_message_id
    helper.edits.clear()

    await manager.close_panel(CHAT, PANEL_MSG)  # no callback event -> Helper edit
    assert helper.edits and "Panel closed" in helper.edits[-1]["text"]
    assert isinstance(
        helper.edits[-1]["entity"],
        (types.InputBotInlineMessageID, types.InputBotInlineMessageID64),
    )
    assert self_client.edit_calls == []
    # Cleanup forgets delivery identity for the closed message.
    assert appearance_media_refs.get_panel_delivery(CHAT, PANEL_MSG) is None


@pytest.mark.asyncio
async def test_appearance_video_ui_upload_select_toggle_clear_and_delete(_fresh, monkeypatch):
    helper, bridge, self_client = _wire(monkeypatch)
    title, body, buttons = await appearance._video_panel(None, "")
    assert title == "Preview Video"
    assert "Preview:" in body and "Videos:" in body
    data_values = []
    for row in buttons:
        for button in getattr(row, "buttons", row):
            value = getattr(button, "data", b"")
            data_values.append(value.decode() if isinstance(value, bytes) else str(value))
    assert "input:appearance:video" in data_values
    assert "action:appearance_toggle_video_preview" in data_values

    data = _video_bytes()

    class _Doc:
        mime_type = "video/mp4"

    class _Message:
        document = _Doc()
        media = object()

    class _SelfDownload:
        async def iter_download(self, media, chunk_size=1):
            yield data[:8]
            yield data[8:]

    class _InputEvent:
        message = _Message()
        client = _SelfDownload()
        media = _Message.media

    inline_obj = types.InputBotInlineMessageID64(
        dc_id=2, owner_id=OWNER, id=PANEL_MSG, access_hash=99,
    )
    helper.edits.clear()
    await appearance._video_input(
        "", CHAT, 1, CHAT, PANEL_MSG, extra="",
        inline_id=inline_obj, event=_InputEvent(),
    )
    assert len(_fresh.bucket.objects) == 1
    key = appearance_media_refs.current_selection_key()
    assert key and _fresh.row["appearance_preview_image_key"] == key
    assert helper.edits and helper.edits[-1]["entity"] is inline_obj
    assert "Video uploaded and selected" in helper.edits[-1]["text"]
    assert self_client.sent_files == [] and self_client.sent_messages == []

    view = await appearance._video_panel(None, "")
    assert view and "**Selected:** video 1" in view[1]
    token = appearance_service.token_from_key(key)
    view = await appearance._toggle_video(None, "", CHAT)
    assert "now OFF" in view[1]
    view = await appearance._toggle_video(None, "", CHAT)
    assert "now ON" in view[1]
    view = await appearance._delete_video(None, token, CHAT)
    assert "deleted" in view[1].lower()
    assert appearance_media_refs.current_selection_key() == ""
    assert _fresh.bucket.objects == {}
    view = await appearance._clear_video(None, "", CHAT)
    assert "No video" in view[1] or "cleared" in view[1].lower()
    assert self_client.sent_files == []


# ── 6. no Saved Messages / no direct Telegram upload / image unchanged ──────

@pytest.mark.asyncio
async def test_feature_sources_have_no_saved_messages_or_telegram_upload_path():
    import inspect

    from backend.bot.handlers import appearance as appearance_handler
    from backend.helper import inline_engine as ie, inline_sender as isender, lifecycle as life
    from backend.helper import panel_edit as pedit, panel_timer as ptimer
    from backend.services import appearance_media_refs as refs, appearance_service as svc
    from backend.helper import panels as panel_mod
    from backend.web import app as web_app

    for module in (
        appearance_handler, svc, refs, ie, isender, life, pedit, ptimer, panel_mod,
        web_app,
    ):
        source = inspect.getsource(module)
        assert "send_file(" not in source
        assert "forward_messages(" not in source
        assert "UploadMediaRequest" not in source
        assert "InputPeerEmpty" not in source
        assert "InputBotInlineResultDocument" not in source
        assert "InputMediaUploadedDocument" not in source
    # No Saved Messages call exists in the media path.
    refs_source = inspect.getsource(refs)
    assert "send_file" not in refs_source
    assert "send_message" not in refs_source
    assert '"me"' not in refs_source
    assert "Saved Messages" not in inspect.getsource(svc)


def test_only_video_routes_are_registered_and_legacy_image_routes_are_absent():
    from backend.web.app import app

    paths = {getattr(route, "path", "") for route in app.routes}
    video_routes = {path for path in paths if str(path).startswith("/appearance/")}
    assert "/appearance/video/{version}/file.mp4" in video_routes
    assert "/appearance/video/{version}/thumb.jpg" in video_routes
    assert not any("image" in path or "preview" in path for path in video_routes)


# ── 7. bandwidth hard limits + accounting ───────────────────────────────────

@pytest.mark.asyncio
async def test_http_video_reserves_egress_bytes_and_honors_policy_denial(_fresh, monkeypatch):
    key = await _select_video(_fresh)
    video_path, _ = _urls(key)
    from backend.services import outbound_bandwidth_service as bw

    calls: list[tuple[str, int]] = []
    original_reserve = bw.reserve_outbound_bytes

    async def spy_reserve(category, byte_count, **kwargs):
        calls.append((category, int(byte_count)))
        return await original_reserve(category, byte_count, **kwargs)

    monkeypatch.setattr(bw, "reserve_outbound_bytes", spy_reserve)
    response = await _http("GET", video_path, {"Range": "bytes=0-9"})
    assert response.status_code == 206
    assert calls and calls[-1] == ("telegram_media", 10)

    # A hard policy refusal prevents any video body from being sent.
    async def deny(action, byte_count=1, **kwargs):
        raise RuntimeError("monthly hard limit reached")

    monkeypatch.setattr(bw, "ensure_action_allowed", deny)
    denied = await _http("GET", video_path, {"Range": "bytes=0-9"})
    assert denied.status_code == 503
    body = denied.content
    assert _fresh.bucket.objects[key][:10] not in body or len(body) < 50
    assert "monthly hard limit" not in denied.text


@pytest.mark.asyncio
async def test_head_does_not_reserve_egress_bytes(_fresh, monkeypatch):
    key = await _select_video(_fresh)
    video_path, _ = _urls(key)
    from backend.services import outbound_bandwidth_service as bw

    calls: list[tuple[str, int]] = []

    async def fail_reserve(category, byte_count, **kwargs):  # pragma: no cover
        calls.append((category, int(byte_count)))
        raise RuntimeError("must not reserve for HEAD")

    monkeypatch.setattr(bw, "reserve_outbound_bytes", fail_reserve)
    head = await _http("HEAD", video_path)
    assert head.status_code == 200
    assert calls == []
