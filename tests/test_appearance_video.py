"""Appearance video preview — HTTP inline-media regression suite.

The tests drive the real panel/inline/lifecycle path with recording fakes and
the real FastAPI app through an HTTP ASGI client:

* Telegram's URL-backed inline video shape is
  ``InputBotInlineResult(type="video")`` with an ``InputWebDocument`` content
  carrying ``DocumentAttributeVideo`` and a separate JPEG ``thumb`` document.
* ``InputBotInlineMessageMediaAuto`` carries the panel caption and keyboard on
  that SAME Helper-owned message.
* Video bytes are fetched by Telegram from the public versioned Render URL.
  There is no ``messages.UploadMediaRequest``, no ``InputPeerEmpty`` upload, no
  Telegram document reference, no Saved Messages path and no separate video
  message.
* A via-bot inline message is edited only by the Helper Bot through
  ``messages.editInlineBotMessage``; the Self-Bot never calls
  ``edit_message(chat_id, msg_id, ...)`` on it.
"""
from __future__ import annotations

import asyncio
import struct
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from telethon import errors, types

from backend.bot.handlers import appearance, misc
from backend.db import client as db_client
from backend.helper import inline_engine, panel_edit
from backend.helper import lifecycle as lifecycle_mod
from backend.helper.inline_sender import send_inline_panel
from backend.helper.panel_render import render
from backend.services import (
    appearance_service,
    egress_emergency,
    outbound_bandwidth_service as bw,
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


def _box(tag: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload) + 8) + tag + payload


def _video_bytes(width: int = 320, height: int = 240, pad: int = 16) -> bytes:
    """A tiny structurally valid MP4: ftyp + moov/mvhd/trak/tkhd/hdlr + mdat."""
    ftyp = _box(b"ftyp", b"isom" + struct.pack(">I", 1) + b"isommp42")
    timescale = 1000
    mvhd = _box(
        b"mvhd",
        b"\x00\x00\x00\x00"
        + struct.pack(">IIII", 0, 0, timescale, 3000)  # 3 seconds
        + b"\x00" * 80,
    )
    tkhd = bytearray(84)
    tkhd[-8:-4] = struct.pack(">I", width << 16)
    tkhd[-4:] = struct.pack(">I", height << 16)
    tkhd_box = _box(b"tkhd", bytes(tkhd))
    hdlr = _box(b"hdlr", b"\x00" * 8 + b"vide" + b"\x00" * 16)
    moov = _box(b"moov", mvhd + _box(b"trak", tkhd_box + _box(b"mdia", hdlr)))
    return ftyp + moov + _box(b"mdat", b"\x00" * pad)


class _RecordingHelper:
    """Helper Bot client: inline answer + Helper-only edit; never uploads."""

    def __init__(self, *, bot_id: int = HELPER_ID):
        self.bot_id = bot_id
        self.handlers: dict[str, object] = {}
        self.requests: list = []
        self.uploaded: list = []
        self.edits: list[dict] = []
        self.sent_messages: list = []
        self.sent_files: list = []
        self.forwarded: list = []

    def on(self, builder):
        def decorator(func):
            self.handlers[type(builder).__name__] = func
            return func

        return decorator

    async def upload_file(self, *args, **kwargs):
        self.uploaded.append({"args": args, "kwargs": kwargs})
        raise AssertionError("Helper must not upload Telegram media for HTTP video")

    async def __call__(self, request):
        self.requests.append(request)
        raise AssertionError(f"unexpected Helper request {type(request).__name__}")

    async def edit_message(self, entity, message=None, text=None, *, buttons=None, **kwargs):
        self.edits.append({"entity": entity, "text": text, "buttons": buttons})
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


class _StoredResult:
    def __init__(self, raw, bridge):
        self.raw = raw
        self.bridge = bridge

    @property
    def result(self):
        return self.raw

    @property
    def type(self):
        return self.raw.type

    @property
    def id(self):
        return self.raw.id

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

    def __init__(self, helper_client):
        self.helper = helper_client
        self.answered: list = []
        self.clicks: list = []
        self.last_query = ""

    def install(self, helper_client):
        self.helper = helper_client
        inline_engine.set_helper_client_ref(helper_client)
        inline_engine.set_helper_username("helper_lo_bot")
        inline_engine.set_helper_id(helper_client.bot_id)
        inline_engine.set_owner_id(OWNER)
        misc.register(helper_client, OWNER)
        inline_engine.register_inline_handler(helper_client, OWNER)
        self._inline_router = helper_client.handlers["InlineQuery"]
        return self

    async def inline_query(self, username, query, entity=None):
        self.last_query = query
        self.answered = []
        event = SimpleNamespace(text=query, sender_id=OWNER, answer=self._answer)
        await self._inline_router(event)
        return [_StoredResult(raw, self) for raw in self.answered]

    async def _answer(self, results):
        self.answered = list(results)
        return True


class _RecordingSelf:
    """Self-Bot client: inline click only; forbidden edits/uploads/Saved paths."""

    def __init__(self, bridge):
        self.bridge = bridge
        self.edit_calls: list = []
        self.delete_calls: list = []
        self.upload_requests: list = []
        self.sent_messages: list = []
        self.sent_files: list = []
        self.forwarded: list = []

    async def inline_query(self, username, query, entity=None):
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

    billing = {
        "ensure_calls": [],
        "reserve_calls": [],
        "admit_calls": [],
        "released": 0,
        "deny_ensure": None,
        "deny_admit": None,
        "deny_reserve": None,
    }

    async def _ensure(action, size, **kwargs):
        billing["ensure_calls"].append((action, size))
        if billing["deny_ensure"] is not None:
            raise billing["deny_ensure"]

    async def _admit(size, *, label, hold_slot=False):
        billing["admit_calls"].append((size, label))
        if billing["deny_admit"] is not None:
            raise billing["deny_admit"]

        class _Admission:
            def release(self):
                billing["released"] += 1

        return _Admission()

    async def _reserve(category, size, **kwargs):
        billing["reserve_calls"].append((category, size))
        if billing["deny_reserve"] is not None:
            raise billing["deny_reserve"]
        return {"ok": True}

    monkeypatch.setattr(bw, "ensure_action_allowed", _ensure)
    monkeypatch.setattr(bw, "reserve_outbound_bytes", _reserve)
    monkeypatch.setattr(egress_emergency, "admit_transfer", _admit)

    yield SimpleNamespace(
        bucket=bucket, row=row, counts=counts, writes=writes, billing=billing,
        monkeypatch=monkeypatch,
    )
    settings_service._cache = dict(settings_service._DEFAULTS)
    settings_service._cache["appearance_page_overrides"] = {}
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
    lifecycle_mod.get_lifecycle().configure(self_client, OWNER)
    return helper, bridge, self_client


async def _select_video(store, *, enable=True, data=None, mime="video/mp4"):
    ok, notice = await appearance_service.install_video(
        data if data is not None else _video_bytes(), mime,
    )
    assert ok is True, notice
    if enable:
        assert settings_service.set_appearance_preview_enabled(True) is True
    key = settings_service.appearance_preview_image_key()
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
    async with httpx.AsyncClient(transport=transport, base_url=PUBLIC_BASE) as client:
        return await client.request(method, path, headers=headers or {})


def _urls(key: str) -> tuple[str, str]:
    token = appearance_service.token_from_key(key)
    return (
        f"/appearance/video/{token}/file.mp4",
        f"/appearance/video/{token}/thumb.jpg",
    )


# ── 1. startup / RAM / settings validation ──────────────────────────────────

@pytest.mark.asyncio
async def test_startup_restores_persisted_selection_into_ram_without_reads(_fresh):
    key = "appearance/preview/" + "a" * 32 + ".mp4"
    _fresh.row["appearance_preview_image_key"] = key
    _fresh.row["appearance_preview_enabled"] = True
    settings_service._loaded = False
    settings_service._cache = {}

    settings_service.load_all()  # the ONE startup DB read
    assert _fresh.counts["load"] == 1
    restored = appearance_service.restore_video_selection_at_startup()
    assert restored == key

    assert settings_service.appearance_preview_image_key() == key
    assert appearance_service.preview_version() == "a" * 32
    assert appearance_service.selected_media_kind() == "video"
    for _ in range(5):
        appearance_service.preview_status()
        appearance_service.preview_version()
        misc._build_menu_buttons()
    # No repeated database polling on Menu/category opens.
    assert _fresh.counts["load"] == 1


def test_settings_rejects_arbitrary_storage_objects():
    assert settings_service.set_appearance_preview_image_key(
        "appearance/preview/" + "a" * 32 + ".mp4"
    ) is True
    assert settings_service.set_appearance_preview_image_key("archive/secret.bin") is False
    assert settings_service.set_appearance_preview_image_key("appearance/video/x.mp4") is False
    assert settings_service.set_appearance_preview_image_key("../../secret.mp4") is False
    assert settings_service.appearance_preview_image_key() == (
        "appearance/preview/" + "a" * 32 + ".mp4"
    )


@pytest.mark.asyncio
async def test_install_selects_and_clear_removes_media(_fresh):
    key = await _select_video(_fresh)
    assert settings_service.appearance_preview_image_key() == key
    assert key.startswith("appearance/preview/") and key.endswith(".mp4")
    assert _fresh.row["appearance_preview_image_key"] == key
    assert settings_service.appearance_preview_enabled() is True

    ok, notice = await appearance_service.clear_selection()
    assert ok is True and "cleared" in notice.lower()
    assert settings_service.appearance_preview_image_key() == ""
    assert appearance_service.selected_media_kind() == ""


@pytest.mark.asyncio
async def test_upload_oversized_video_is_rejected_without_storage_write(_fresh, monkeypatch):
    data = _video_bytes()
    monkeypatch.setattr(appearance_service, "MAX_VIDEO_BYTES", len(data) - 1)
    ok, notice = await appearance_service.install_video(data, "video/mp4")
    assert ok is False
    assert "larger" in notice.lower()
    assert _fresh.bucket.uploads == 0
    assert _fresh.bucket.objects == {}


@pytest.mark.asyncio
async def test_non_mp4_video_is_rejected(_fresh):
    # A structurally valid WebM must not be stored for the MP4-only HTTP route.
    def ebml(eid: bytes, payload: bytes) -> bytes:
        return eid + bytes([0x80 | len(payload)]) + payload

    webm = (
        ebml(b"\x1a\x45\xdf\xa3", ebml(b"\x42\x82", b"webm"))
        + ebml(
            b"\x18\x53\x80\x67",
            ebml(b"\x15\x49\xa9\x66", ebml(b"\x2a\xd7\xb1", b"\x0f\x42\x40"))
            + ebml(
                b"\x16\x54\xae\x6b",
                ebml(
                    b"\xae",
                    ebml(b"\x83", b"x")
                    + ebml(b"\xe0", ebml(b"\xb0", b"\x01\x40") + ebml(b"\xba", b"\x00\xf0")),
                ),
            ),
        )
    )
    ok, notice = await appearance_service.install_video(webm, "video/webm")
    assert ok is False
    assert "mp4" in notice.lower()
    assert _fresh.bucket.uploads == 0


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

    # The endpoint reuses the existing bandwidth accounting and admission.
    assert ("telegram_media", len(data)) in _fresh.billing["reserve_calls"]
    assert _fresh.billing["released"] >= 1

    thumb = await _http("GET", thumb_path)
    assert thumb.status_code == 200
    assert thumb.headers["content-type"] == "image/jpeg"
    assert thumb.headers["content-length"] == str(len(thumb.content))
    assert thumb.content.startswith(b"\xff\xd8")
    assert "VIDEO" not in thumb.text.upper()


@pytest.mark.asyncio
async def test_render_endpoint_head_and_range_requests_work(_fresh):
    key = await _select_video(_fresh)
    data = _fresh.bucket.objects[key]
    video_path, _ = _urls(key)
    downloads = _fresh.bucket.downloads

    head = await _http("HEAD", video_path)
    assert head.status_code == 200
    assert head.content == b""
    assert head.headers["content-type"] == "video/mp4"
    assert head.headers["content-length"] == str(len(data))
    assert head.headers["accept-ranges"] == "bytes"
    # HEAD reserves no egress bytes.
    assert _fresh.billing["reserve_calls"] == []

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
    assert suffix.headers["content-range"] == (
        f"bytes {len(data) - 5}-{len(data) - 1}/{len(data)}"
    )

    malformed = await _http("GET", video_path, {"Range": "bytes=999999-"})
    assert malformed.status_code == 416
    assert malformed.headers["content-range"] == f"bytes */{len(data)}"
    assert malformed.content != data

    multi = await _http("GET", video_path, {"Range": "bytes=0-1,3-4"})
    assert multi.status_code == 416
    bad_unit = await _http("GET", video_path, {"Range": "items=0-1"})
    assert bad_unit.status_code == 416

    # All served from the bounded RAM cache: one Storage download total.
    assert _fresh.bucket.downloads == downloads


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
    new_key = await _select_video(_fresh, data=_video_bytes(pad=32))
    assert new_key != key
    assert (await _http("GET", old_path)).status_code == 404
    assert (await _http("GET", _urls(new_key)[0])).status_code == 200


@pytest.mark.asyncio
async def test_http_video_reserves_egress_bytes_and_honors_policy_denial(_fresh):
    key = await _select_video(_fresh)
    video_path, thumb_path = _urls(key)
    data = _fresh.bucket.objects[key]

    # Hard monthly/daily limit refusal -> 503, fail closed, no bytes served,
    # admission released so no slot leaks.
    _fresh.billing["reserve_calls"].clear()
    released_before = _fresh.billing["released"]
    _fresh.billing["deny_reserve"] = bw.OutboundBandwidthExceededError(
        "monthly", 4_000_000_000, len(data), 4_000_000_000,
    )
    response = await _http("GET", video_path)
    assert response.status_code == 503
    assert response.content != data
    assert _fresh.billing["released"] == released_before + 1
    assert ("telegram_media", len(data)) in _fresh.billing["reserve_calls"]

    # Staged policy / untrusted measurement refusal -> 503.
    _fresh.billing["deny_reserve"] = None
    _fresh.billing["deny_ensure"] = bw.OutboundBandwidthPolicyError(
        bw.ACTION_SINGLE_MEDIA, 90, 0, "tier denies it",
    )
    response = await _http("GET", video_path)
    assert response.status_code == 503
    assert response.content != data

    # Emergency admission refusal -> 503 before reservation.
    _fresh.billing["deny_ensure"] = None
    _fresh.billing["deny_admit"] = egress_emergency.EgressEmergencyDenied(
        "emergency_daily_transfer_budget", "cap reached",
    )
    response = await _http("GET", thumb_path)
    assert response.status_code == 503
    assert response.status_code == 503 and response.content != b""


# ── 3. Helper inline video result / ownership / reuse ───────────────────────

@pytest.mark.asyncio
async def test_helper_creates_same_message_http_video_panel_with_keyboard(_fresh, monkeypatch):
    key = await _select_video(_fresh)
    helper, bridge, self_client = _wire(monkeypatch)
    downloads_before = _fresh.bucket.downloads

    ok = await send_inline_panel(self_client, CHAT, "menu")
    assert ok is True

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
    # Declared web-document sizes stay unknown (0), like Telegram's own Bot API
    # server (TDLib): Telegram checks the declared size at setInlineBotResults
    # time and rejects an oversized declaration with WEBDOCUMENT_SIZE_TOO_BIG.
    assert result.content.size == 0
    assert result.content.size != len(_fresh.bucket.objects[key])
    assert result.thumb.url == expected_thumb
    assert result.thumb.mime_type == "image/jpeg"
    assert result.thumb.size == 0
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

    # Same originating chat, Helper attribution, no direct Telegram upload.
    assert len(bridge.clicks) == 1
    assert bridge.clicks[0]["chat_id"] == CHAT
    assert bridge.clicks[0]["result"] is result
    session = lifecycle_mod.get_lifecycle().sessions.get(CHAT, PANEL_MSG)
    assert session is not None and session.inline_message_id
    assert appearance_service.delivered_state(CHAT, PANEL_MSG) == ("video", token)
    assert helper.uploaded == [] and helper.requests == [] and helper.sent_files == []
    assert self_client.edit_calls == [] and self_client.upload_requests == []
    assert self_client.sent_files == [] and self_client.sent_messages == []
    assert self_client.forwarded == [] and helper.forwarded == []
    assert _fresh.bucket.downloads - downloads_before <= 1
    assert appearance_service.cached_video_bytes() >= len(_fresh.bucket.objects[key])


@pytest.mark.asyncio
async def test_repeated_menu_and_category_opens_reuse_panel_without_upload_or_new_message(
    _fresh, monkeypatch,
):
    key = await _select_video(_fresh)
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
    assert await send_inline_panel(self_client, CHAT, "profile") is True
    assert len(bridge.clicks) == clicks_before
    assert helper.edits[-1]["text"].find("Profile") >= 0 or "People" in helper.edits[-1]["text"]
    assert self_client.edit_calls == []
    assert _fresh.bucket.uploads == 1
    assert _fresh.bucket.downloads == downloads_before
    assert appearance_service.delivered_state(CHAT, PANEL_MSG) == (
        "video", appearance_service.token_from_key(key),
    )
    # Repeated HTTP reads of the URL come from RAM, not Storage.
    video_path, thumb_path = _urls(key)
    assert (await _http("GET", video_path)).status_code == 200
    assert (await _http("HEAD", video_path)).status_code == 200
    assert (await _http("GET", thumb_path)).status_code == 200
    assert _fresh.bucket.downloads == downloads_before


@pytest.mark.asyncio
async def test_category_independence_and_main_page_scoping(_fresh):
    key = await _select_video(_fresh)
    token = appearance_service.token_from_key(key)
    for page_id in appearance_service.MAIN_PAGE_IDS:
        base = [render(appearance_service.default_title(page_id), "body", [])]
        built = await appearance_service.apply_to_inline_results(page_id, "", base)
        assert isinstance(built[0], types.InputBotInlineResult), page_id
        assert built[0].type == "video"
        assert isinstance(built[0].send_message, types.InputBotInlineMessageMediaAuto)
        assert built[0].send_message.reply_markup is not None
        assert token in built[0].content.url
        assert token in built[0].thumb.url

    for page_id, extra in (("appearance_video", ""), ("menu", "sub"), ("del", "q:25")):
        base = [render("X", "body", [])]
        built = await appearance_service.apply_to_inline_results(page_id, extra, base)
        assert isinstance(built[0].send_message, types.InputBotInlineMessageText)
        assert getattr(built[0], "content", None) is None
        assert getattr(built[0], "thumb", None) is None


@pytest.mark.asyncio
async def test_restart_restores_selection_and_rebuilds_http_result_without_upload_or_saved(
    _fresh, monkeypatch,
):
    key = await _select_video(_fresh)
    helper1, bridge1, self1 = _wire(monkeypatch)
    assert await send_inline_panel(self1, CHAT, "menu") is True

    # Simulate a process restart: RAM state is gone, durable settings remain.
    appearance_service.reset_delivery_state()
    lifecycle_mod._lifecycle = None
    inline_engine._inline_send_waiters.clear()
    settings_service._cache = dict(settings_service._DEFAULTS)
    settings_service._cache["appearance_page_overrides"] = {}
    settings_service._cache["appearance_preview_enabled"] = True
    settings_service._cache["appearance_preview_image_key"] = _fresh.row[
        "appearance_preview_image_key"
    ]
    settings_service._loaded = True
    appearance_service.restore_video_selection_at_startup()

    helper2, bridge2, self2 = _wire(monkeypatch)
    downloads_before = _fresh.bucket.downloads
    assert await send_inline_panel(self2, CHAT, "menu") is True
    assert len(bridge2.clicks) == 1
    result = bridge2.answered[0]
    assert isinstance(result, types.InputBotInlineResult) and result.type == "video"
    assert result.content.url.endswith(
        f"/appearance/video/{appearance_service.token_from_key(key)}/file.mp4"
    )
    assert _fresh.bucket.uploads == 1
    assert _fresh.bucket.downloads - downloads_before == 1
    assert helper2.uploaded == [] and self2.sent_files == []
    assert helper2.sent_messages == [] and self2.sent_messages == []


@pytest.mark.asyncio
async def test_selection_change_replaces_panel_with_new_video_url_not_stale_key(
    _fresh, monkeypatch,
):
    key_a = await _select_video(_fresh, data=_video_bytes(pad=16))
    helper, bridge, self_client = _wire(monkeypatch)
    assert await send_inline_panel(self_client, CHAT, "menu") is True
    token_a = appearance_service.token_from_key(key_a)
    old_url = f"{PUBLIC_BASE}/appearance/video/{token_a}/file.mp4"
    assert bridge.answered[0].content.url == old_url
    assert len(bridge.clicks) == 1

    key_b = await _select_video(_fresh, data=_video_bytes(pad=64))
    token_b = appearance_service.token_from_key(key_b)
    assert key_b != key_a
    assert await send_inline_panel(self_client, CHAT, "menu") is True
    assert len(bridge.clicks) == 2
    newest = bridge.answered[0]
    assert newest.type == "video"
    assert newest.content.url == f"{PUBLIC_BASE}/appearance/video/{token_b}/file.mp4"
    assert newest.content.size == 0 and newest.thumb.size == 0
    assert token_a not in newest.content.url and token_a not in newest.thumb.url
    assert isinstance(newest.send_message, types.InputBotInlineMessageMediaAuto)
    assert newest.send_message.reply_markup is not None
    # New panel in the same origin chat; old Helper-owned message deleted via
    # the normal replacement path, never edited by the Self-Bot.
    assert bridge.clicks[-1]["chat_id"] == CHAT
    assert self_client.edit_calls == []
    assert (CHAT, [PANEL_MSG]) in self_client.delete_calls
    assert appearance_service.delivered_state(CHAT, PANEL_MSG + 1) == ("video", token_b)
    assert appearance_service.delivered_state(CHAT, PANEL_MSG) is None
    assert (await _http("GET", _urls(key_a)[0])).status_code == 404
    assert (await _http("GET", _urls(key_b)[0])).status_code == 200
    assert helper.uploaded == [] and self_client.sent_files == []


@pytest.mark.asyncio
async def test_failed_video_preparation_is_reported_explicitly_and_never_stale(
    _fresh, monkeypatch,
):
    key = await _select_video(_fresh)
    helper, bridge, self_client = _wire(monkeypatch)
    appearance_service.forget_video_cache()
    _fresh.bucket.fail_download = True
    assert await send_inline_panel(self_client, CHAT, "menu") is True

    result = bridge.answered[0]
    assert result.type == "article"
    assert isinstance(result.send_message, types.InputBotInlineMessageText)
    assert "Video preview failed:" in result.send_message.message
    assert "could not be read" in result.send_message.message
    assert "https://" not in result.send_message.message
    assert getattr(result, "content", None) is None
    assert getattr(result, "thumb", None) is None
    assert appearance_service.delivered_state(CHAT, PANEL_MSG) == ("text", "")
    assert helper.uploaded == [] and self_client.sent_files == []
    # Fail closed while storage is unavailable: no stale cached bytes are served.
    assert (await _http("GET", _urls(key)[0])).status_code == 503
    _fresh.bucket.fail_download = False
    # Selecting another video invalidates the failed version permanently.
    new_key = await _select_video(_fresh, data=_video_bytes(pad=32))
    assert (await _http("GET", _urls(key)[0])).status_code == 404
    assert (await _http("GET", _urls(new_key)[0])).status_code == 200


@pytest.mark.asyncio
async def test_answer_rejecting_video_result_falls_back_to_explicit_text_failure(
    _fresh, monkeypatch,
):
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
    assert calls["n"] == 2
    assert len(delivered) == 1
    fallback = delivered[0][0]
    assert isinstance(fallback.send_message, types.InputBotInlineMessageText)
    assert "Video preview failed:" in fallback.send_message.message
    assert "https://" not in fallback.send_message.message
    assert helper.uploaded == []
    assert inline_engine.last_inline_answer("menu")["ok"] is False


@pytest.mark.asyncio
async def test_video_result_tl_shape_serializes_with_consistent_metadata(_fresh, monkeypatch):
    from telethon.tl import functions

    key = await _select_video(_fresh)
    data = _fresh.bucket.objects[key]
    helper, bridge, self_client = _wire(monkeypatch)
    assert await send_inline_panel(self_client, CHAT, "menu") is True

    result = bridge.answered[0]
    token = appearance_service.token_from_key(key)
    assert isinstance(result, types.InputBotInlineResult)
    assert result.type == "video"
    assert result.title and len(result.title) <= 255
    assert isinstance(result.send_message, types.InputBotInlineMessageMediaAuto)
    assert result.content.url == f"{PUBLIC_BASE}/appearance/video/{token}/file.mp4"
    assert result.thumb.url == f"{PUBLIC_BASE}/appearance/video/{token}/thumb.jpg"
    assert result.content.url.startswith("https://")
    assert result.thumb.url.startswith("https://")
    assert result.content.mime_type == "video/mp4"
    assert result.thumb.mime_type == "image/jpeg"
    assert result.content.size == 0 and result.thumb.size == 0
    attrs = result.content.attributes
    assert len(attrs) == 1 and isinstance(attrs[0], types.DocumentAttributeVideo)
    assert attrs[0].w > 0 and attrs[0].h > 0 and attrs[0].duration > 0
    assert result.content.size != len(data)

    request = functions.messages.SetInlineBotResultsRequest(
        query_id=1, results=[result], cache_time=0,
    )
    encoded = bytes(request)
    assert encoded and len(encoded) > 0
    # One result carries both the media and the panel keyboard.
    assert _keyboard_data(result.send_message.reply_markup)
    assert helper.uploaded == [] and self_client.sent_files == []


@pytest.mark.asyncio
async def test_large_mp4_uses_unknown_declared_size_and_stays_bounded(_fresh, monkeypatch):
    from telethon.tl import functions

    # Above the previously observed ~5.27 MB live object, still under 20 MB.
    large = _video_bytes(pad=5_400_000)
    key = await _select_video(_fresh, data=large)
    helper, bridge, self_client = _wire(monkeypatch)
    downloads = _fresh.bucket.downloads

    assert await send_inline_panel(self_client, CHAT, "menu") is True
    result = bridge.answered[0]
    assert result.type == "video"
    assert result.content.size == 0 and result.thumb.size == 0
    assert result.content.url.endswith(
        f"/appearance/video/{appearance_service.token_from_key(key)}/file.mp4"
    )
    assert _fresh.bucket.uploads == 1
    assert _fresh.bucket.downloads == downloads
    request = functions.messages.SetInlineBotResultsRequest(
        query_id=1, results=[result], cache_time=0,
    )
    assert bytes(request)
    # Repeated opens reuse the cached object and same URL; no new upload or
    # Storage read, and no full HTTP response is generated by rendering.
    downloads_after = _fresh.bucket.downloads
    assert await send_inline_panel(self_client, CHAT, "menu") is True
    assert _fresh.bucket.uploads == 1
    assert _fresh.bucket.downloads == downloads_after
    assert helper.uploaded == [] and helper.sent_files == []


@pytest.mark.asyncio
async def test_webdocument_size_rejection_is_media_failure_and_panel_lifecycle_survives(
    _fresh, monkeypatch,
):
    from telethon.tl import functions

    await _select_video(_fresh)
    helper, bridge, self_client = _wire(monkeypatch)
    request = functions.messages.SetInlineBotResultsRequest(
        query_id=1, results=[], cache_time=0,
    )
    exc = errors.WebdocumentSizeTooBigError(request=request)
    assert inline_engine.is_media_result_rejection(exc) is True
    # An unrelated failure is still not classified as a media rejection.
    assert inline_engine.is_media_result_rejection(
        errors.FloodWaitError(request=request, capture=1)
    ) is False

    calls = {"n": 0}
    accept = bridge._answer

    async def rejecting_answer(results):
        results = list(results)
        calls["n"] += 1
        if isinstance(results[0].send_message, types.InputBotInlineMessageMediaAuto):
            raise exc
        return await accept(results)

    bridge._answer = rejecting_answer
    # Full panel lifecycle: the Helper's rejected media answer falls back to a
    # bounded text panel instead of zero results / create_panel failure.
    assert await send_inline_panel(self_client, CHAT, "menu") is True
    assert calls["n"] == 2
    assert len(bridge.clicks) == 1
    fallback = bridge.clicks[0]["result"]
    assert isinstance(fallback, types.InputBotInlineResult)
    assert isinstance(fallback.send_message, types.InputBotInlineMessageText)
    assert "Video preview failed:" in fallback.send_message.message
    assert "WebdocumentSizeTooBigError" in fallback.send_message.message
    assert len(fallback.send_message.message) < 1200
    assert "https://" not in fallback.send_message.message
    assert "panel:save" in _keyboard_data(fallback.send_message.reply_markup)
    assert getattr(fallback, "content", None) is None
    assert getattr(fallback, "thumb", None) is None
    answer = inline_engine.last_inline_answer("menu")
    assert answer["ok"] is False
    assert "media delivery failed (WebdocumentSizeTooBigError)" in answer["error"]
    assert helper.uploaded == [] and helper.sent_files == []
    assert self_client.sent_files == [] and self_client.forwarded == []
    session = lifecycle_mod.get_lifecycle().sessions.get(CHAT, PANEL_MSG)
    assert session is not None and session.inline_message_id


@pytest.mark.asyncio
async def test_prepare_refuses_stale_selection_after_concurrent_change(_fresh):
    key_a = await _select_video(_fresh)
    token_a = appearance_service.token_from_key(key_a)
    await _select_video(_fresh, data=_video_bytes(pad=32))
    assert await appearance_service.prepare_video_delivery(token_a) is False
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


def test_http_policy_insecure_base_url_disables_video_delivery(_fresh, monkeypatch):
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://insecure.example")
    assert appearance_service.public_base_url() == ""
    assert appearance_service.preview_active() is False
    _fresh.monkeypatch.setenv("PUBLIC_BASE_URL", PUBLIC_BASE)


@pytest.mark.asyncio
async def test_close_and_edits_use_helper_inline_identity_only(_fresh, monkeypatch):
    await _select_video(_fresh)
    helper, bridge, self_client = _wire(monkeypatch)
    assert await send_inline_panel(self_client, CHAT, "menu") is True
    assert helper.edits == []

    lifecycle = lifecycle_mod.get_lifecycle()
    await lifecycle.close_panel(CHAT, PANEL_MSG)
    assert len(helper.edits) == 1
    assert isinstance(
        helper.edits[0]["entity"],
        (types.InputBotInlineMessageID, types.InputBotInlineMessageID64),
    )
    assert "closed" in helper.edits[0]["text"].lower()
    assert helper.edits[0]["buttons"] == []
    assert self_client.edit_calls == []


@pytest.mark.asyncio
async def test_repeated_panel_opens_same_video_reuse_stable_url_without_extra_prepare(
    _fresh, monkeypatch,
):
    key = await _select_video(_fresh)
    token = appearance_service.token_from_key(key)
    expected_video = f"{PUBLIC_BASE}/appearance/video/{token}/file.mp4"
    expected_thumb = f"{PUBLIC_BASE}/appearance/video/{token}/thumb.jpg"
    helper, bridge, self_client = _wire(monkeypatch)

    assert await send_inline_panel(self_client, CHAT, "menu") is True
    assert bridge.answered[0].content.url == expected_video
    assert bridge.answered[0].thumb.url == expected_thumb
    clicks = len(bridge.clicks)
    uploads = _fresh.bucket.uploads
    downloads = _fresh.bucket.downloads

    for page in ("menu", "profile", "settings", "menu"):
        assert await send_inline_panel(self_client, CHAT, page) is True
    assert len(bridge.clicks) == clicks
    assert _fresh.bucket.uploads == uploads
    assert _fresh.bucket.downloads == downloads
    assert helper.edits

    lifecycle = lifecycle_mod.get_lifecycle()
    await lifecycle.close_panel(CHAT, PANEL_MSG)
    assert await send_inline_panel(self_client, CHAT, "menu") is True
    assert len(bridge.clicks) == clicks + 1
    assert bridge.answered[-1].content.url == expected_video
    assert bridge.answered[-1].thumb.url == expected_thumb
    assert _fresh.bucket.uploads == uploads
    assert _fresh.bucket.downloads == downloads
    assert helper.uploaded == []


@pytest.mark.asyncio
async def test_video_http_conditional_validators_and_304_without_body(_fresh):
    key = await _select_video(_fresh)
    data = _fresh.bucket.objects[key]
    video_path, thumb_path = _urls(key)
    appearance_service.forget_video_cache()
    downloads = _fresh.bucket.downloads

    first = await _http("GET", video_path)
    assert first.status_code == 200 and first.content == data
    etag = first.headers["etag"]
    last_modified = first.headers["last-modified"]
    assert etag.startswith('"') and etag.endswith('"')
    assert last_modified.endswith("GMT")
    assert first.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert first.headers["accept-ranges"] == "bytes"
    assert _fresh.bucket.downloads == downloads + 1

    _fresh.billing["reserve_calls"].clear()
    matching = await _http("GET", video_path, {"If-None-Match": etag})
    assert matching.status_code == 304
    assert matching.content == b""
    assert matching.headers["etag"] == etag
    assert matching.headers["last-modified"] == last_modified
    assert "immutable" in matching.headers["cache-control"]
    assert _fresh.billing["reserve_calls"] == []

    weak = await _http("GET", video_path, {"If-None-Match": "W/" + etag})
    assert weak.status_code == 304 and weak.content == b""
    listed = await _http(
        "GET", video_path, {"If-None-Match": f'"other", {etag}'},
    )
    assert listed.status_code == 304 and listed.content == b""
    wildcard = await _http("HEAD", video_path, {"If-None-Match": "*"})
    assert wildcard.status_code == 304 and wildcard.content == b""

    ims_match = await _http(
        "GET", video_path, {"If-Modified-Since": last_modified},
    )
    assert ims_match.status_code == 304 and ims_match.content == b""
    ims_old = await _http(
        "GET", video_path,
        {"If-Modified-Since": "Wed, 31 Dec 2025 00:00:00 GMT"},
    )
    assert ims_old.status_code == 200 and ims_old.content == data
    precedence = await _http("GET", video_path, {
        "If-None-Match": '"miss"',
        "If-Modified-Since": last_modified,
    })
    assert precedence.status_code == 200 and precedence.content == data

    head_miss = await _http("HEAD", video_path, {"If-None-Match": '"miss"'})
    assert head_miss.status_code == 200 and head_miss.content == b""
    assert head_miss.headers["content-length"] == str(len(data))
    assert head_miss.headers["etag"] == etag

    conditional_range = await _http("GET", video_path, {
        "Range": "bytes=5-14", "If-None-Match": etag,
    })
    assert conditional_range.status_code == 304
    assert conditional_range.content == b""
    partial = await _http("GET", video_path, {
        "Range": "bytes=5-14", "If-None-Match": '"miss"',
    })
    assert partial.status_code == 206
    assert partial.content == data[5:15]
    assert partial.headers["content-range"] == f"bytes 5-14/{len(data)}"
    assert partial.headers["content-length"] == "10"
    assert partial.headers["etag"] == etag
    assert partial.headers["last-modified"] == last_modified

    invalid = await _http("GET", video_path, {
        "Range": "bytes=999999-", "If-None-Match": '"miss"',
    })
    assert invalid.status_code == 416
    assert invalid.content != data
    assert invalid.headers["etag"] == etag
    assert invalid.headers["content-range"] == f"bytes */{len(data)}"

    thumb = await _http("GET", thumb_path)
    assert thumb.status_code == 200
    thumb_etag = thumb.headers["etag"]
    assert thumb_etag != etag
    thumb_304 = await _http("GET", thumb_path, {"If-None-Match": thumb_etag})
    assert thumb_304.status_code == 304 and thumb_304.content == b""
    assert _fresh.bucket.downloads == downloads + 1


@pytest.mark.asyncio
async def test_appearance_http_diagnostics_are_bounded_aggregates(_fresh):
    key = await _select_video(_fresh)
    video_path, _ = _urls(key)
    token = appearance_service.token_from_key(key)
    appearance_service.reset_appearance_http_diagnostics()

    first = await _http("GET", video_path)
    etag = first.headers["etag"]
    await _http("GET", video_path, {"Range": "bytes=0-9"})
    await _http("GET", video_path, {"If-None-Match": etag})
    await _http("HEAD", video_path)

    stats = appearance_service.appearance_http_stats()
    by_key = {
        (item["route"], item["method"], item["status"], item["response_kind"], item["cache_outcome"]): item
        for item in stats
    }
    full = by_key[("video", "GET", 200, "full", "200")]
    assert full["request_count"] == 1
    assert full["response_bytes"] == len(_fresh.bucket.objects[key])
    partial = by_key[("video", "GET", 206, "partial", "206")]
    assert partial["request_count"] == 1 and partial["response_bytes"] == 10
    cached = by_key[("video", "GET", 304, "none", "304")]
    assert cached["request_count"] == 1 and cached["response_bytes"] == 0
    head = by_key[("video", "HEAD", 200, "none", "200")]
    assert head["request_count"] == 1 and head["response_bytes"] == 0
    assert token not in repr(stats)
    assert "appearance/video" not in repr(stats)


def test_supervisor_does_not_call_removed_video_ref_restore():
    from pathlib import Path

    source = (
        Path(__file__).resolve().parents[1]
        / "backend" / "runtime" / "supervisor.py"
    ).read_text(encoding="utf-8")
    assert "load_video_refs" not in source


# ── 4. UI / gallery and source-wide safety ──────────────────────────────────

@pytest.mark.asyncio
async def test_video_gallery_ui_select_toggle_clear_and_delete(_fresh):
    key = await _select_video(_fresh, enable=False)
    token = appearance_service.token_from_key(key)
    state = await appearance_service.gallery()
    assert state["items"][0]["kind"] == "video"
    assert state["items"][0]["mime"] == "video/mp4"
    assert state["selected_key"] == key

    title, body, buttons = appearance._preview_view(state)
    assert "Video" in title
    data = [
        getattr(button, "data", b"").decode()
        for row in buttons
        for button in getattr(row, "buttons", row)
    ]
    assert f"action:appearance_select:{token}" in data
    assert f"action:appearance_delete:{token}" in data
    assert "action:appearance_toggle_preview" in data
    assert "input:appearance:video" in data

    settings_service.set_appearance_preview_enabled(True)
    ok, notice = await appearance_service.select_image(token)
    assert ok is True, notice
    ok, notice = await appearance_service.delete_image(token)
    assert ok is True, notice
    assert settings_service.appearance_preview_image_key() == ""
    assert _fresh.bucket.objects == {}


@pytest.mark.asyncio
async def test_feature_sources_have_no_saved_messages_or_telegram_upload_path():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "backend"
    needles = (
        "UploadMediaRequest",
        "InputPeerEmpty",
        "appearance_media_refs",
        "schedule_video_repair",
        "ensure_video_document",
    )
    offenders: list[str] = []
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        for needle in needles:
            if needle in text:
                offenders.append(f"{path.relative_to(root)}: {needle}")
    assert offenders == []
    service = (root / "services" / "appearance_service.py").read_text(encoding="utf-8")
    # No Saved Messages send/forward/relay in the Appearance service.
    assert "Saved Messages" not in service or "never" in service.lower()
    assert "send_file(" not in service
    assert "forward_messages(" not in service


def test_video_routes_are_registered_and_static_fallback_does_not_shadow_them():
    from backend.web import app as web_app

    paths = {getattr(route, "path", "") for route in web_app.app.routes}
    assert "/appearance/video/{version}/file.mp4" in paths
    assert "/appearance/video/{version}/thumb.jpg" in paths
    assert "/appearance/image/{version}" in paths  # image feature preserved
    assert "/appearance/preview/{version}" in paths
