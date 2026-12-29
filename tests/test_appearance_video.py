"""Appearance video gallery and the two independent Telegram delivery methods.

These tests exercise the real inline-result builder, the service caches, the
Singleton Helper Bot / self-client boundaries (through fakes), and the panel
lifecycle. They never contact Telegram, Supabase or any provider.
"""
from __future__ import annotations

import asyncio
import logging
import struct
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon.tl import functions, types

from backend.bot.handlers import appearance
from backend.helper import client as helper_client_mod
from backend.helper import inline_engine
from backend.helper import lifecycle as lifecycle_mod
from backend.helper import panels
from backend.helper import symbols as sym
from backend.helper.panel_render import render
from backend.services import (
    appearance_service,
    outbound_bandwidth_service as bw,
    panel_settings_repository,
    settings_service,
)

CHAT = -1001234567890
MSG = 700
NEW_MSG = 701
OWNER = 4242


UTC = timezone.utc
NOW = datetime.now(UTC)
DAY = NOW.strftime("%Y-%m-%d")
MONTH = NOW.strftime("%Y-%m")


def _box(tag: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload) + 8) + tag + payload


def png_bytes(width: int = 2, height: int = 2) -> bytes:
    import zlib

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x11\x22\x33" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw))
        + _chunk(b"IEND", b"")
    )


def _policy_snapshot(
    effective: int,
    *,
    trusted: bool = True,
    measurement_status: str | None = None,
    render_partial: bool = False,
) -> dict:
    current = datetime.now(UTC).isoformat()
    return {
        "trusted": trusted,
        "state": "available" if trusted else "unavailable",
        "detail": "" if trusted else "policy observation is unavailable.",
        "tier": bw._policy_tier(effective),
        "effective_monthly_bytes": int(effective),
        "render_monthly_bytes": int(effective),
        "governor_monthly_bytes": 0,
        "policy_floor_bytes": 0,
        "monthly_limit_bytes": bw.MONTHLY_TARGET_BYTES,
        "monthly_period": datetime.now(UTC).strftime("%Y-%m"),
        "latest_data_at": current,
        "checked_at": current,
        "render_available": trusted,
        "render_partial": render_partial,
        "measurement_status": measurement_status
        or ("trusted" if trusted else "unavailable"),
        "measurement_detail": "" if trusted else "policy observation is unavailable.",
    }


def _install_policy(monkeypatch, effective: int, **kwargs) -> None:
    monkeypatch.setattr(
        bw, "_policy_snapshot", _policy_snapshot(effective, **kwargs)
    )


def mp4_bytes(
    width: int = 3840,
    height: int = 2160,
    duration_ms: int = 10_000,
    pad: int = 16,
) -> bytes:
    """A small structurally valid MP4 header with real metadata boxes."""
    ftyp = _box(b"ftyp", b"isom" + struct.pack(">I", 1) + b"isommp42")
    timescale = 1000
    duration = max(1, duration_ms * timescale // 1000)
    mvhd = _box(
        b"mvhd",
        b"\x00\x00\x00\x00"
        + struct.pack(">IIII", 0, 0, timescale, duration)
        + b"\x00" * 80,
    )
    tkhd_payload = bytearray(84)
    tkhd_payload[-8:-4] = struct.pack(">I", width << 16)
    tkhd_payload[-4:] = struct.pack(">I", height << 16)
    tkhd = _box(b"tkhd", bytes(tkhd_payload))
    hdlr = _box(b"hdlr", b"\x00\x00\x00\x00" + b"\x00" * 4 + b"vide" + b"\x00" * 16)
    mdia = _box(b"mdia", hdlr)
    trak = _box(b"trak", tkhd + mdia)
    moov = _box(b"moov", mvhd + trak)
    payload = ftyp + moov + _box(b"mdat", b"\x00" * pad)
    return payload


def _ebml_element(element_id: bytes, payload: bytes) -> bytes:
    assert len(payload) < 127
    return element_id + bytes([0x80 | len(payload)]) + payload


def webm_bytes(width: int = 1920, height: int = 1080) -> bytes:
    ebml_header = _ebml_element(b"\x1a\x45\xdf\xa3", _ebml_element(b"\x42\x82", b"webm"))
    info = _ebml_element(
        b"\x15\x49\xa9\x66",
        _ebml_element(b"\x2a\xd7\xb1", (1_000_000).to_bytes(3, "big"))
        + _ebml_element(b"\x44\x89", struct.pack(">d", 5000.0)),
    )
    video = _ebml_element(
        b"\xe0",
        _ebml_element(b"\xb0", width.to_bytes(2, "big"))
        + _ebml_element(b"\xba", height.to_bytes(2, "big")),
    )
    track = _ebml_element(
        b"\xae", _ebml_element(b"\x83", b"\x01") + video
    )
    tracks = _ebml_element(b"\x16\x54\xae\x6b", track)
    segment = _ebml_element(b"\x18\x53\x80\x67", info + tracks)
    return ebml_header + segment


class _Bucket:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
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
        return self.objects[path]

    def list(self, path=None, options=None):
        prefix = f"{path.rstrip('/')}/" if path else ""
        entries = []
        for key in sorted(self.objects):
            if not key.startswith(prefix):
                continue
            name = key[len(prefix):]
            if "/" in name:
                continue
            entries.append({
                "name": name,
                "created_at": "2026-01-01T00:00:00Z",
                "metadata": {"size": len(self.objects[key])},
            })
        return entries


class _Storage:
    def __init__(self, bucket):
        self.bucket = bucket

    def from_(self, _bucket):
        return self.bucket


class _DB:
    def __init__(self, bucket):
        self.storage = _Storage(bucket)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    settings_service._cache = dict(settings_service._DEFAULTS)
    settings_service._cache["appearance_page_overrides"] = {}
    settings_service._loaded = True
    appearance_service.reset_delivery_state()
    for name in (
        "PUBLIC_BASE_URL",
        "RENDER_EXTERNAL_URL",
        "APPEARANCE_MEDIA_BUCKET",
        "ARCHIVE_MEDIA_BUCKET",
        "APPEARANCE_VIDEO_DELIVERY",
    ):
        monkeypatch.delenv(name, raising=False)
    row: dict = {}

    def _update(field, value):
        row[field] = value
        return True

    monkeypatch.setattr(panel_settings_repository, "update_field", _update)
    monkeypatch.setattr(
        panel_settings_repository, "load", lambda: dict(row) if row else None
    )
    yield
    appearance_service.reset_delivery_state()


@pytest.fixture
def store(monkeypatch):
    from backend.db import client as db_client

    bucket = _Bucket()
    monkeypatch.setattr(db_client, "get_db", lambda: _DB(bucket))
    monkeypatch.setenv("APPEARANCE_MEDIA_BUCKET", "appearance-assets")
    return bucket


class _FakeHelper:
    def __init__(
        self,
        *,
        fail_upload: bool = False,
        resolved_peer=None,
        peer_error: Exception | None = None,
        request_error: Exception | None = None,
        fetch_error: Exception | None = None,
    ):
        self.fail_upload = fail_upload
        self.uploaded: list[tuple[str | None, bytes]] = []
        self.upload_attempts = 0
        self.requests: list = []
        self.fetched: list[tuple[object, list[int]]] = []
        self.peer_lookups: list[object] = []
        self.resolved_peer = (
            resolved_peer if resolved_peer is not None else types.InputPeerSelf()
        )
        self.peer_error = peer_error
        self.request_error = request_error
        self.fetch_error = fetch_error
        self.dynamic_documents = False
        self.bot_document = SimpleNamespace(
            id=9001, access_hash=111, file_reference=b"bot-server-ref"
        )
        self.relay_document = SimpleNamespace(
            id=9002, access_hash=333, file_reference=b"bot-relay-ref"
        )

    async def get_input_entity(self, entity):
        await asyncio.sleep(0)
        self.peer_lookups.append(entity)
        if self.peer_error is not None:
            raise self.peer_error
        return self.resolved_peer

    async def upload_file(self, file, file_name=None, **kwargs):
        await asyncio.sleep(0)
        self.upload_attempts += 1
        if self.fail_upload:
            raise RuntimeError("upload refused")
        self.uploaded.append((file_name, file.read()))
        return types.InputFileBig(id=1, parts=1, name=file_name or "x")

    async def __call__(self, request):
        await asyncio.sleep(0)
        self.requests.append(request)
        if self.request_error is not None:
            raise self.request_error
        if self.dynamic_documents:
            number = len(self.requests)
            return SimpleNamespace(document=SimpleNamespace(
                id=9000 + number,
                access_hash=111,
                file_reference=f"bot-server-ref-{number}".encode(),
            ))
        return SimpleNamespace(document=self.bot_document)

    async def get_messages(self, entity, ids):
        await asyncio.sleep(0)
        self.fetched.append((entity, list(ids)))
        if self.fetch_error is not None:
            raise self.fetch_error
        return [SimpleNamespace(
            id=ids[0],
            media=SimpleNamespace(document=self.relay_document),
        )]


class _FakeSelf:
    def __init__(self, *, fail_forward: bool = False, fail_send: bool = False):
        self.fail_forward = fail_forward
        self.fail_send = fail_send
        self.sends: list[tuple[str, bytes, dict]] = []
        self.forwards: list[tuple[str, int]] = []
        self.deletes: list[tuple[str, list[int]]] = []
        self.owner_document = SimpleNamespace(
            id=8001, access_hash=222, file_reference=b"owner-ref"
        )

    async def send_file(self, entity, file, **kwargs):
        await asyncio.sleep(0)
        if self.fail_send:
            raise RuntimeError("send refused")
        self.sends.append((entity, file.read(), kwargs))
        return SimpleNamespace(
            id=555,
            media=SimpleNamespace(document=self.owner_document),
        )

    async def forward_messages(self, entity, message_ids):
        await asyncio.sleep(0)
        if self.fail_forward:
            raise RuntimeError("forward refused")
        self.forwards.append((entity, message_ids))
        return SimpleNamespace(id=777)

    async def delete_messages(self, entity, ids):
        self.deletes.append((entity, list(ids)))


@pytest.fixture
def clients(monkeypatch):
    helper = _FakeHelper()
    self_client = _FakeSelf()
    monkeypatch.setattr(helper_client_mod, "is_available", lambda: True)
    monkeypatch.setattr(helper_client_mod, "get_client", lambda: helper)
    monkeypatch.setattr(inline_engine, "get_self_client", lambda: self_client)
    monkeypatch.setattr(inline_engine, "get_helper_username", lambda: "TestHelperBot")
    monkeypatch.setattr(inline_engine, "get_owner_id", lambda: OWNER)
    return helper, self_client


async def _install_video(store, data: bytes | None = None) -> str:
    data = data or mp4_bytes()
    ok, notice = await appearance_service.install_video(data)
    assert ok is True, notice
    assert settings_service.set_appearance_preview_enabled(True) is True
    appearance_service.reset_delivery_state()
    return appearance_service.preview_version()


def _data(rows) -> list[str]:
    out: list[str] = []
    for row in rows or []:
        for button in getattr(row, "buttons", row):
            value = getattr(button, "data", None)
            out.append(value.decode() if isinstance(value, bytes) else str(value))
    return out


# ── validation: no arbitrary media limits, no byte changes ───────────────────

def test_video_validation_keeps_original_bytes_and_accepts_large_media():
    data = mp4_bytes(width=7680, height=4320, duration_ms=24 * 60 * 60 * 1000)
    before = bytes(data)

    mime, width, height, duration_ms = appearance_service.validate_video(
        data, "video/mp4"
    )

    assert mime == "video/mp4"
    assert (width, height) == (7680, 4320)
    assert duration_ms == 24 * 60 * 60 * 1000
    assert data == before  # validation is read-only
    # No resolution/duration/quality rejection: only Telegram's byte ceiling.
    assert appearance_service.MAX_VIDEO_BYTES == 2 * 1024 * 1024 * 1024


def test_webm_validation_reads_container_metadata_without_transcoding():
    data = webm_bytes(width=1920, height=1080)
    before = bytes(data)

    mime, width, height, duration_ms = appearance_service.validate_video(
        data, "video/webm"
    )

    assert mime == "video/webm"
    assert (width, height) == (1920, 1080)
    assert duration_ms == 5000
    assert data == before


def test_video_sniffing_rejects_non_video_and_mismatched_declared_mime():
    with pytest.raises(appearance_service.VideoRejected):
        appearance_service.validate_video(b"not a video")
    with pytest.raises(appearance_service.VideoRejected):
        appearance_service.validate_video(mp4_bytes(), "video/webm")


# ── gallery and UI ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_video_upload_is_stored_untouched_and_selected(store):
    data = mp4_bytes()
    ok, notice = await appearance_service.install_video(data, "video/mp4")

    assert ok is True, notice
    assert settings_service.set_appearance_preview_enabled(True) is True
    version = appearance_service.preview_version()
    key = settings_service.appearance_preview_image_key()
    assert key == f"appearance/preview/{version}.mp4"
    assert store.objects[key] == data  # original bytes kept exactly
    assert appearance_service.selected_media_kind() == "video"
    assert appearance_service.preview_active() is True  # no public URL needed

    state = await appearance_service.gallery()
    assert state["items"][0]["kind"] == "video"
    assert state["items"][0]["mime"] == "video/mp4"
    assert state["items"][0]["active"] is True


@pytest.mark.asyncio
async def test_video_gallery_panel_offers_video_upload_and_shows_selection(store):
    await _install_video(store)

    title, body, buttons = appearance._preview_view(
        await appearance_service.gallery()
    )
    data = _data(buttons)

    assert "Video" in title
    assert "video preview" in body
    assert "**Selected:** video 1" in body
    assert f"input:{appearance._PANEL}:video" in data
    assert f"input:{appearance._PANEL}:image" in data
    _home_title, home_body, _ = await appearance._home(None, "")
    assert "video selected" in home_body


# ── delivery method 1: server-cache upload ──────────────────────────────────

@pytest.mark.asyncio
async def test_server_cache_upload_builds_video_result_and_reuses_cache(
    store, clients,
):
    helper, self_client = clients
    data = mp4_bytes()
    version = await _install_video(store, data)
    key = settings_service.appearance_preview_image_key()
    assert store.objects[key] == data

    results = [render("LifeOS", "Choose a category:", [("Save", "panel:save")])]
    first = await appearance_service.apply_to_inline_results("menu", "", results)
    second = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [("Save", "panel:save")])]
    )

    result = first[0]
    assert isinstance(result, types.InputBotInlineResultDocument)
    assert result.type == "video"
    assert isinstance(result.document, types.InputDocument)
    assert result.document.id == 9001
    assert result.document.access_hash == 111
    assert result.document.file_reference == b"bot-server-ref"
    caption = result.send_message.message
    assert "Choose a category:" in caption
    assert "LifeOS" in caption
    assert "https://" not in caption
    assert result.send_message.reply_markup is not None
    assert second[0].document.id == 9001

    # One upload and one server-cache download for repeated panel renders.
    assert len(helper.uploaded) == 1
    assert helper.uploaded[0][1] == data  # original bytes uploaded untouched
    assert store.downloads == 1
    assert appearance_service.cached_video_document(version) == result.document

    # The uploaded media keeps the original resolution/duration attributes.
    media = helper.requests[0].media
    video_attr = next(
        a for a in media.attributes if isinstance(a, types.DocumentAttributeVideo)
    )
    assert (video_attr.w, video_attr.h) == (3840, 2160)
    assert video_attr.duration == 10
    assert video_attr.supports_streaming is True
    assert self_client.sends == []  # server-cache method creates no owner message


@pytest.mark.asyncio
async def test_server_cache_upload_is_single_flight(store, clients):
    helper, _self = clients
    await _install_video(store)

    documents = await asyncio.gather(
        appearance_service.ensure_video_document(),
        appearance_service.ensure_video_document(),
        appearance_service.ensure_video_document(),
    )

    assert [d.id for d in documents] == [9001, 9001, 9001]
    assert len(helper.uploaded) == 1


# ── delivery method 2: Telegram file-ID (Saved Messages relay) ──────────────

@pytest.mark.asyncio
async def test_telegram_file_id_method_uses_bot_scoped_document_and_reuses_it(
    store, clients, monkeypatch,
):
    helper, self_client = clients
    monkeypatch.setenv(
        "APPEARANCE_VIDEO_DELIVERY",
        appearance_service.VIDEO_DELIVERY_TELEGRAM_FILE_ID,
    )
    data = mp4_bytes()
    version = await _install_video(store, data)

    built = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )
    result = built[0]
    assert result.type == "video"
    # The result uses the HELPER BOT's document, never the owner's access hash.
    assert result.document.id == 9002
    assert result.document.access_hash == 333
    assert result.document.file_reference == b"bot-relay-ref"
    assert helper.uploaded == []  # no Helper Bot upload under this method
    assert store.downloads == 1

    # Saved Messages received the original bytes, the relay was cleaned up,
    # and the saved message itself was NOT deleted.
    assert len(self_client.sends) == 1
    entity, sent_bytes, kwargs = self_client.sends[0]
    assert entity == "me"
    assert sent_bytes == data
    assert kwargs["mime_type"] == "video/mp4"
    assert self_client.forwards == [("TestHelperBot", 555)]
    assert helper.fetched == [(None, [777])]
    assert ("TestHelperBot", [777]) in self_client.deletes
    assert ("TestHelperBot", [555]) not in self_client.deletes

    # A second render reuses the cached bot document with no new upload,
    # forward, or download.
    again = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )
    assert again[0].document.id == 9002
    assert len(self_client.sends) == 1
    assert len(self_client.forwards) == 1
    assert store.downloads == 1
    assert appearance_service.cached_video_document(
        version, appearance_service.VIDEO_DELIVERY_TELEGRAM_FILE_ID
    ) == result.document


@pytest.mark.asyncio
async def test_file_id_refresh_reuses_saved_message_without_reuploading(
    store, clients, monkeypatch,
):
    helper, self_client = clients
    monkeypatch.setenv(
        "APPEARANCE_VIDEO_DELIVERY",
        appearance_service.VIDEO_DELIVERY_TELEGRAM_FILE_ID,
    )
    await _install_video(store)
    await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )
    assert len(self_client.sends) == 1

    # Telegram rejected the bot's cached file reference: drop the document but
    # keep the Saved Messages reference, then refresh by forwarding again.
    appearance_service.invalidate_video_delivery()
    refreshed = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )

    assert refreshed[0].type == "video"
    assert refreshed[0].document.id == 9002
    assert len(self_client.sends) == 1  # same bytes were NOT uploaded again
    assert len(self_client.forwards) == 2
    assert store.downloads == 1


@pytest.mark.asyncio
async def test_file_id_relay_failure_falls_back_to_server_cache(
    store, clients, monkeypatch,
):
    helper, self_client = clients
    self_client.fail_forward = True
    monkeypatch.setenv(
        "APPEARANCE_VIDEO_DELIVERY",
        appearance_service.VIDEO_DELIVERY_TELEGRAM_FILE_ID,
    )
    await _install_video(store)

    built = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )

    assert built[0].type == "video"
    assert built[0].document.id == 9001  # helper-bot server-cache document
    assert len(helper.uploaded) == 1
    assert len(self_client.sends) == 1  # saved copy remains in Saved Messages


# ── failure -> working text panel; stale cache; transitions ─────────────────

@pytest.mark.asyncio
async def test_all_video_delivery_failure_falls_back_to_working_text_panel(
    store, monkeypatch,
):
    helper = _FakeHelper(fail_upload=True)
    self_client = _FakeSelf()
    monkeypatch.setattr(helper_client_mod, "is_available", lambda: True)
    monkeypatch.setattr(helper_client_mod, "get_client", lambda: helper)
    monkeypatch.setattr(inline_engine, "get_self_client", lambda: self_client)
    monkeypatch.setattr(inline_engine, "get_helper_username", lambda: "")
    await _install_video(store)

    built = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [("Save", "panel:save")])]
    )

    message = built[0].send_message
    assert isinstance(message, types.InputBotInlineMessageText)
    assert "LifeOS" in message.message
    assert "Choose a category:" in message.message
    assert "https://" not in message.message
    assert message.no_webpage is True
    assert message.reply_markup is not None
    assert appearance_service.contains_media_result(built) is False


@pytest.mark.asyncio
async def test_a_new_selection_never_serves_stale_video_or_old_document(
    store, clients,
):
    helper, _self = clients
    first = await _install_video(store, mp4_bytes())
    await appearance_service.ensure_video_document(first)
    assert helper.uploaded and appearance_service.cached_video_document(first).id == 9001

    second = await _install_video(store, webm_bytes())
    assert second != first
    assert appearance_service.cached_video_document(first) is None
    built = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )
    assert built[0].type == "video"
    # A different container version was uploaded from its own bytes.
    assert helper.uploaded[-1][0].endswith(".webm")
    assert len(helper.uploaded) == 2

    # Disabling preview removes media entirely and never leaves a stale video.
    assert settings_service.set_appearance_preview_enabled(False) is True
    disabled = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )
    assert isinstance(disabled[0].send_message, types.InputBotInlineMessageText)


@pytest.mark.asyncio
async def test_video_transition_replaces_panel_and_failed_replace_keeps_it(
    store, monkeypatch,
):
    await _install_video(store)
    assert await appearance_service.delivery_ready() is True
    appearance_service.note_delivered(CHAT, MSG, ("text", ""))

    calls: list = []

    class _Lifecycle:
        def __init__(self, ok: bool):
            self.ok = ok
            self.sessions = type(
                "S", (), {"current_nav": lambda _self, c, m: ("menu", "")}
            )()

        async def replace_panel(self, *args):
            calls.append(args)
            return self.ok

    monkeypatch.setattr(panels, "get_lifecycle", lambda: _Lifecycle(True))
    assert await panels._replace_for_delivery(
        "menu", "LifeOS", "Choose a category:", CHAT, MSG, home_view=True
    ) is True
    assert calls == [(CHAT, MSG, "menu", "")]

    # The old panel is retained when replacement fails: no delete, no crash.
    calls.clear()
    appearance_service.note_delivered(CHAT, MSG, ("text", ""))
    monkeypatch.setattr(panels, "get_lifecycle", lambda: _Lifecycle(False))
    assert await panels._replace_for_delivery(
        "menu", "LifeOS", "Choose a category:", CHAT, MSG, home_view=True
    ) is False
    assert calls == [(CHAT, MSG, "menu", "")]
    assert appearance_service.delivered_state(CHAT, MSG) == ("text", "")


@pytest.mark.asyncio
async def test_video_panel_replacement_records_new_state_and_drops_old_session(
    monkeypatch,
):
    manager = lifecycle_mod.PanelLifecycleManager()

    class _Client:
        def __init__(self):
            self.deleted = []

        async def delete_messages(self, chat_id, ids):
            self.deleted.append((chat_id, list(ids)))

    client = _Client()
    manager.configure(client, OWNER)
    manager.sessions.create(CHAT, MSG, panel_type="menu", extra="")

    async def _trigger(self_client, chat_id, query):
        return True, CHAT, NEW_MSG, ""

    monkeypatch.setattr(inline_engine, "trigger", _trigger)
    appearance_service.note_built("menu", ("video", "v" * 32))
    replaced = await manager.replace_panel(CHAT, MSG, "menu", "")

    assert replaced is True
    assert manager.sessions.get(CHAT, MSG) is None
    assert manager.sessions.get(CHAT, NEW_MSG) is not None
    assert appearance_service.delivered_state(CHAT, NEW_MSG) == ("video", "v" * 32)
    assert client.deleted == [(CHAT, [MSG])]


def test_media_rejection_classification_covers_video_and_document_errors():
    assert inline_engine.is_media_result_rejection(
        type("DocumentInvalidError", (Exception,), {})("document invalid")
    )
    from telethon.errors import RPCError

    class _FakeRpc(RPCError):
        def __init__(self, message):
            Exception.__init__(self, message)

    assert inline_engine.is_media_result_rejection(
        _FakeRpc("VIDEO_CONTENT_INVALID")
    )
    assert not inline_engine.is_media_result_rejection(
        type("FloodWaitError", (Exception,), {})("A wait of 5 seconds is required")
    )


@pytest.mark.asyncio
async def test_video_select_action_edits_same_panel_without_replacing_message(
    store, clients, monkeypatch,
):
    await _install_video(store)
    token = appearance_service.preview_version()
    manager = lifecycle_mod.PanelLifecycleManager()
    client = SimpleNamespace(deleted=[])

    async def _delete_messages(chat_id, ids):
        client.deleted.append((chat_id, list(ids)))

    client.delete_messages = _delete_messages
    manager.configure(client, OWNER)

    edits: list = []

    class _Event:
        chat_id = CHAT
        message_id = MSG
        sender_id = OWNER

        async def answer(self, *args, **kwargs):
            return True

        async def edit(self, text, **kwargs):
            edits.append((text, kwargs))
            return True

    manager.sessions.create(CHAT, MSG, panel_type="appearance", extra="")
    manager.sessions.push_nav(CHAT, MSG, "appearance_preview", "")
    monkeypatch.setattr(panels, "get_lifecycle", lambda: manager)
    appearance.register(SimpleNamespace(on=lambda *a, **k: None), OWNER)

    await panels.dispatch_click(
        _Event(), f"action:appearance_select:{token}", CHAT, MSG, OWNER
    )

    assert edits
    assert "video preview" in edits[-1][0]
    assert client.deleted == []
    assert manager.sessions.get(CHAT, MSG) is not None
    assert manager.sessions.get(CHAT, NEW_MSG) is None


# ── second selection, resolved peer, diagnostics and stale-preview rules ───

@pytest.mark.asyncio
async def test_two_distinct_media_objects_have_distinct_tokens_and_keep_selection(store):
    ok, notice = await appearance_service.install_image(png_bytes(3, 3))
    assert ok is True, notice
    image_key = settings_service.appearance_preview_image_key()
    ok, notice = await appearance_service.install_video(mp4_bytes())
    assert ok is True, notice
    video_key = settings_service.appearance_preview_image_key()
    assert image_key != video_key

    state = await appearance_service.gallery()
    assert state["count"] == 2
    by_kind = {item["kind"]: item for item in state["items"]}
    assert set(by_kind) == {"image", "video"}
    assert by_kind["image"]["key"] == image_key
    assert by_kind["video"]["key"] == video_key
    assert by_kind["image"]["token"] != by_kind["video"]["token"]

    ok, notice = await appearance_service.select_image(by_kind["image"]["token"])
    assert ok is True, notice
    assert settings_service.appearance_preview_image_key() == image_key
    ok, notice = await appearance_service.select_image(by_kind["video"]["token"])
    assert ok is True, notice
    assert settings_service.appearance_preview_image_key() == video_key
    refreshed = await appearance_service.gallery()
    active = [item for item in refreshed["items"] if item["active"]]
    assert [item["key"] for item in active] == [video_key]


@pytest.mark.asyncio
async def test_server_cache_resolves_valid_peer_and_delivers_selected_video(
    store, clients,
):
    helper, _self = clients
    await _install_video(store)
    version = appearance_service.preview_version()

    built = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )

    assert helper.peer_lookups == ["me"]
    request = helper.requests[0]
    assert isinstance(request, functions.messages.UploadMediaRequest)
    assert isinstance(request.peer, types.InputPeerSelf)
    assert not isinstance(request.peer, types.InputPeerEmpty)
    assert built[0].type == "video"
    assert built[0].id == f"video:{version}:0"


@pytest.mark.asyncio
async def test_invalid_peer_and_delivery_errors_fall_back_promptly(
    store, clients, monkeypatch, caplog,
):
    helper, self_client = clients
    helper.resolved_peer = types.InputPeerEmpty()
    helper.fetch_error = ValueError("owner entity missing")
    monkeypatch.setattr(appearance_service, "_VIDEO_UPLOAD_TIMEOUT_S", 0.05)
    monkeypatch.setattr(appearance_service, "_VIDEO_RPC_TIMEOUT_S", 0.05)
    monkeypatch.setattr(appearance_service, "_VIDEO_DELIVERY_BUDGET_S", 0.2)
    await _install_video(store)

    start = time.monotonic()
    with caplog.at_level(
        logging.WARNING, logger="backend.services.appearance_service"
    ):
        built = await appearance_service.apply_to_inline_results(
            "menu", "", [render("LifeOS", "Choose a category:", [])]
        )
    elapsed = time.monotonic() - start

    assert elapsed < 0.5
    message = built[0].send_message
    assert isinstance(message, types.InputBotInlineMessageText)
    assert "Video preview delivery failed" in message.message
    assert helper.uploaded == []  # invalid peer failed before any byte upload
    assert self_client.sends  # file-id fallback sent, then its fetch failed
    logs = "\n".join(record.getMessage() for record in caplog.records)
    assert "method=server_cache" in logs
    assert "stage=resolve_peer" in logs
    assert "InvalidResolvedPeer" in logs
    assert "method=telegram_file_id" in logs
    assert "stage=relay_fetch" in logs
    assert "error=ValueError" in logs
    assert appearance_service.video_delivery_blocked() is True
    assert appearance_service.desired_state() == ("text", "")


@pytest.mark.asyncio
async def test_file_id_failure_exposes_exact_stage_without_leaking_message(
    store, clients, monkeypatch, caplog,
):
    helper, _self = clients
    monkeypatch.setenv(
        "APPEARANCE_VIDEO_DELIVERY",
        appearance_service.VIDEO_DELIVERY_TELEGRAM_FILE_ID,
    )
    helper.fetch_error = ValueError(
        "SECRET token=https://private.example/session?key=abc"
    )
    helper.request_error = RuntimeError("server cache refused SECRET")
    await _install_video(store)

    with caplog.at_level(
        logging.WARNING, logger="backend.services.appearance_service"
    ):
        built = await appearance_service.apply_to_inline_results(
            "menu", "", [render("LifeOS", "Choose a category:", [])]
        )

    logs = "\n".join(record.getMessage() for record in caplog.records)
    assert "method=telegram_file_id" in logs
    assert "stage=relay_fetch" in logs
    assert "error=ValueError" in logs
    assert "traceback=" in logs and "get_messages" in logs
    assert "method=server_cache" in logs
    assert "stage=upload_media" in logs
    assert "SECRET" not in logs
    assert "private.example" not in logs
    assert isinstance(built[0].send_message, types.InputBotInlineMessageText)
    assert "SECRET" not in built[0].send_message.message
    assert helper.fetched == [(None, [777])]


@pytest.mark.asyncio
async def test_second_selected_video_delivers_its_own_media_and_result_id(
    store, clients,
):
    helper, _self = clients
    helper.dynamic_documents = True
    first_data = mp4_bytes(pad=16)
    second_data = mp4_bytes(width=1920, height=1080, pad=64)
    first = await _install_video(store, first_data)
    first_built = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )
    first_document_id = first_built[0].document.id

    second = await _install_video(store, second_data)
    assert second != first
    second_built = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )

    assert helper.uploaded[-1][1] == second_data  # second object's exact bytes
    assert helper.uploaded[-1][0].endswith(f"{second}.mp4")
    assert second_built[0].type == "video"
    assert second_built[0].document.id != first_document_id
    assert second_built[0].id != first_built[0].id
    assert second in second_built[0].id and first not in second_built[0].id


@pytest.mark.asyncio
async def test_different_selected_images_have_distinct_photo_result_ids_and_urls(
    store, monkeypatch,
):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://lifeos.example")
    ok, _ = await appearance_service.install_image(png_bytes(2, 2))
    assert ok is True
    assert settings_service.set_appearance_preview_enabled(True) is True
    appearance_service.reset_delivery_state()
    first = appearance_service.preview_version()
    first_built = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )

    ok, _ = await appearance_service.install_image(png_bytes(4, 3))
    assert ok is True
    appearance_service.reset_delivery_state()
    second = appearance_service.preview_version()
    second_built = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )

    assert first != second
    assert first_built[0].type == "photo" and second_built[0].type == "photo"
    assert first_built[0].id != second_built[0].id
    assert first in first_built[0].id and second in second_built[0].id
    assert first in first_built[0].content.url
    assert second in second_built[0].content.url
    assert first not in second_built[0].content.url


@pytest.mark.asyncio
async def test_failed_video_cannot_leave_old_image_presented_as_new_selection(
    store, monkeypatch,
):
    helper = _FakeHelper(fail_upload=True)
    self_client = _FakeSelf(fail_send=True)
    monkeypatch.setattr(helper_client_mod, "is_available", lambda: True)
    monkeypatch.setattr(helper_client_mod, "get_client", lambda: helper)
    monkeypatch.setattr(inline_engine, "get_self_client", lambda: self_client)
    monkeypatch.setattr(inline_engine, "get_helper_username", lambda: "TestHelperBot")
    monkeypatch.setattr(inline_engine, "get_owner_id", lambda: OWNER)
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://lifeos.example")

    ok, notice = await appearance_service.install_image(png_bytes(3, 3))
    assert ok is True, notice
    assert settings_service.set_appearance_preview_enabled(True) is True
    old_image = appearance_service.preview_version()
    assert await appearance_service.delivery_ready() is True
    appearance_service.note_delivered(CHAT, MSG, ("media", old_image))

    ok, notice = await appearance_service.install_video(mp4_bytes())
    assert ok is True, notice
    assert await appearance_service.prepare_video_delivery() is False
    assert appearance_service.needs_new_message(CHAT, MSG) is True

    # The replacement build is text (never a video result claiming success),
    # and it visibly states that delivery failed.
    built = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )
    message = built[0].send_message
    assert isinstance(message, types.InputBotInlineMessageText)
    assert "Choose a category:" in message.message
    assert "Video preview delivery failed" in message.message
    assert "https://" not in message.message
    assert appearance_service.claim_built("menu") == ("text", "")

    # If the replacement itself fails, the OLD image text must carry an explicit
    # failure notice instead of looking like the new selection succeeded.
    class _FailedLifecycle:
        sessions = type(
            "S",
            (),
            {
                "current_nav": lambda _self, c, m: ("menu", ""),
                "is_root_view": lambda _self, c, m: True,
            },
        )()

        async def replace_panel(self, *args):
            return False

        def get_render(self, chat_id, msg_id):
            return None

        def set_render(self, chat_id, msg_id, text, new_repr):
            return None

    monkeypatch.setattr(panels, "get_lifecycle", lambda: _FailedLifecycle())
    edits: list = []

    class _Event:
        async def edit(self, text, **kwargs):
            edits.append((text, kwargs))

    await panels._render_and_edit(
        _Event(), ("LifeOS", "Choose a category:", []), "menu",
        CHAT, MSG, home_view=True,
    )
    assert edits
    text = edits[-1][0]
    assert "Choose a category:" in text
    assert "Video preview could not be delivered" in text
    assert "not the newly selected video" in text
    assert appearance_service.delivered_state(CHAT, MSG) == (
        "media", old_image
    )


@pytest.mark.asyncio
async def test_failed_video_repaint_is_prompt_and_prepare_retries(
    store, clients,
):
    helper, self_client = clients
    helper.fail_upload = True
    self_client.fail_send = True
    await _install_video(store)

    first = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )
    assert isinstance(first[0].send_message, types.InputBotInlineMessageText)
    attempts = helper.upload_attempts
    assert attempts == 1

    second = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )
    assert isinstance(second[0].send_message, types.InputBotInlineMessageText)
    assert helper.upload_attempts == attempts  # cooldown: no repaint retry storm

    helper.fail_upload = False
    self_client.fail_send = False
    assert await appearance_service.prepare_video_delivery() is True
    assert appearance_service.video_delivery_blocked() is False
    third = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )
    assert third[0].type == "video"


@pytest.mark.asyncio
async def test_hanging_video_delivery_times_out_promptly_and_falls_back(
    store, clients, monkeypatch,
):
    helper, self_client = clients

    async def _hang(*args, **kwargs):
        await asyncio.sleep(5)

    helper.upload_file = _hang
    self_client.send_file = _hang
    monkeypatch.setattr(appearance_service, "_VIDEO_UPLOAD_TIMEOUT_S", 0.05)
    monkeypatch.setattr(appearance_service, "_VIDEO_RPC_TIMEOUT_S", 0.05)
    monkeypatch.setattr(appearance_service, "_VIDEO_DELIVERY_BUDGET_S", 0.15)
    await _install_video(store)

    start = time.monotonic()
    built = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )
    elapsed = time.monotonic() - start

    assert elapsed < 0.5
    message = built[0].send_message
    assert isinstance(message, types.InputBotInlineMessageText)
    assert "Video preview delivery failed" in message.message
    failure = appearance_service.video_delivery_failure()
    assert failure is not None
    assert "Timeout" in failure["error_type"]


def test_video_delivery_timeouts_are_bounded_below_one_minute():
    assert 0 < appearance_service._VIDEO_UPLOAD_TIMEOUT_S < 60
    assert 0 < appearance_service._VIDEO_RPC_TIMEOUT_S < 60
    assert 0 < appearance_service._VIDEO_DELIVERY_BUDGET_S < 60
    assert appearance_service._VIDEO_FAILURE_TTL_S > 0


# ── Appearance staged-bandwidth exception (90% tier) ────────────────────────

@pytest.fixture
def policy_store(_outbound_bandwidth_test_accounting):
    return _outbound_bandwidth_test_accounting


@pytest.mark.asyncio
async def test_appearance_image_upload_works_at_90_percent_tier(
    store, monkeypatch, policy_store,
):
    _install_policy(monkeypatch, 3_600_000_000)
    data = png_bytes()

    ok, notice = await appearance_service.install_image(data, "image/png")

    assert ok is True, notice
    key = settings_service.appearance_preview_image_key()
    assert store.objects[key] == data
    assert policy_store["state"]["monthly"]["bytes"] == len(data)
    assert bw.classify_outbound_action("storage_upload") == bw.ACTION_STORAGE_UPLOAD
    assert bw.classify_outbound_action("telegram_media") == bw.ACTION_SINGLE_MEDIA


@pytest.mark.asyncio
async def test_appearance_video_upload_works_at_90_percent_tier(
    store, monkeypatch, policy_store,
):
    _install_policy(monkeypatch, 3_600_000_000)
    data = mp4_bytes()

    ok, notice = await appearance_service.install_video(data, "video/mp4")

    assert ok is True, notice
    key = settings_service.appearance_preview_image_key()
    assert store.objects[key] == data
    assert policy_store["state"]["monthly"]["bytes"] == len(data)
    assert appearance_service.selected_media_kind() == "video"


@pytest.mark.asyncio
async def test_server_cache_video_delivery_works_at_90_percent_tier(
    store, clients, monkeypatch, policy_store,
):
    helper, self_client = clients
    _install_policy(monkeypatch, 3_600_000_000)
    data = mp4_bytes()
    await _install_video(store, data)

    built = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )

    assert built[0].type == "video"
    assert built[0].document.id == 9001
    assert helper.uploaded and helper.uploaded[0][1] == data
    assert self_client.sends == []
    assert policy_store["state"]["monthly"]["bytes"] == 2 * len(data)


@pytest.mark.asyncio
async def test_file_id_video_delivery_works_at_90_percent_tier(
    store, clients, monkeypatch, policy_store,
):
    helper, self_client = clients
    monkeypatch.setenv(
        "APPEARANCE_VIDEO_DELIVERY",
        appearance_service.VIDEO_DELIVERY_TELEGRAM_FILE_ID,
    )
    _install_policy(monkeypatch, 3_600_000_000)
    data = mp4_bytes()
    await _install_video(store, data)

    built = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )

    assert built[0].type == "video"
    assert built[0].document.id == 9002
    assert len(self_client.sends) == 1
    assert helper.uploaded == []
    assert policy_store["state"]["monthly"]["bytes"] == 2 * len(data)


@pytest.mark.asyncio
async def test_file_id_fallback_to_server_cache_still_works_at_90_percent_tier(
    store, clients, monkeypatch, policy_store,
):
    helper, self_client = clients
    self_client.fail_forward = True
    monkeypatch.setenv(
        "APPEARANCE_VIDEO_DELIVERY",
        appearance_service.VIDEO_DELIVERY_TELEGRAM_FILE_ID,
    )
    _install_policy(monkeypatch, 3_600_000_000)
    data = mp4_bytes()
    await _install_video(store, data)

    built = await appearance_service.apply_to_inline_results(
        "menu", "", [render("LifeOS", "Choose a category:", [])]
    )

    assert built[0].type == "video"
    assert built[0].document.id == 9001
    assert len(helper.uploaded) == 1
    assert len(self_client.sends) == 1
    assert policy_store["state"]["monthly"]["bytes"] == 3 * len(data)


# ── narrow scope and retained policy controls ───────────────────────────────

@pytest.mark.asyncio
async def test_appearance_scope_exempts_only_its_two_upload_classes(
    monkeypatch, policy_store,
):
    _install_policy(monkeypatch, 3_600_000_000)

    # Outside the explicit scope both classes stay denied at tier 90.
    for action in (bw.ACTION_STORAGE_UPLOAD, bw.ACTION_SINGLE_MEDIA):
        with pytest.raises(bw.OutboundBandwidthPolicyError):
            await bw.ensure_action_allowed(action, 100)
    for category in ("storage_upload", "telegram_media"):
        with pytest.raises(bw.OutboundBandwidthPolicyError):
            await bw.reserve_outbound_bytes(category, 100)
        assert bw.classify_outbound_action(category) in (
            bw.ACTION_STORAGE_UPLOAD,
            bw.ACTION_SINGLE_MEDIA,
        )
    with pytest.raises(bw.OutboundBandwidthPolicyError):
        await bw.ensure_action_allowed(bw.ACTION_APPEARANCE_PREVIEW, 100)
    assert policy_store["state"] == {}

    with bw.appearance_preview_scope():
        assert await bw.ensure_action_allowed(bw.ACTION_STORAGE_UPLOAD, 100)
        assert await bw.ensure_action_allowed(bw.ACTION_SINGLE_MEDIA, 100)
        assert await bw.ensure_action_allowed(bw.ACTION_APPEARANCE_PREVIEW, 100)
        assert await bw.reserve_outbound_bytes("storage_upload", 100)
        assert await bw.reserve_outbound_bytes("telegram_media", 100)
    assert policy_store["state"]["monthly"]["bytes"] == 200


@pytest.mark.asyncio
async def test_appearance_scope_does_not_exempt_unrelated_actions(
    monkeypatch,
):
    _install_policy(monkeypatch, 3_600_000_000)

    with bw.appearance_preview_scope():
        for action in (
            bw.ACTION_AUTOMATIC_MEDIA,
            bw.ACTION_BULK_MEDIA,
            bw.ACTION_PROVIDER_MEDIA,
            bw.ACTION_FILE_UPLOAD,
            bw.ACTION_REUPLOAD,
            bw.ACTION_MEDIA_FORWARD,
            bw.ACTION_UNKNOWN,
        ):
            with pytest.raises(bw.OutboundBandwidthPolicyError):
                await bw.ensure_action_allowed(action, 100)
        for category in (
            "provider_media",
            "stt_upload",
            "rename_reupload",
            "file_upload",
            "media_forward",
            "bulk_media",
            "album_media",
            "automatic_media",
        ):
            with pytest.raises(bw.OutboundBandwidthPolicyError):
                await bw.reserve_outbound_bytes(category, 100)


@pytest.mark.asyncio
async def test_automatic_media_still_overrides_appearance_scope(monkeypatch):
    _install_policy(monkeypatch, 3_600_000_000)

    with bw.appearance_preview_scope():
        with bw.automatic_media_scope():
            for action in (bw.ACTION_STORAGE_UPLOAD, bw.ACTION_SINGLE_MEDIA):
                with pytest.raises(bw.OutboundBandwidthPolicyError):
                    await bw.ensure_action_allowed(action, 100)
            with pytest.raises(bw.OutboundBandwidthPolicyError):
                await bw.reserve_outbound_bytes("storage_upload", 100)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["image", "video"])
async def test_appearance_upload_still_blocked_by_4gb_monthly_hard_limit(
    store, monkeypatch, policy_store, kind,
):
    _install_policy(monkeypatch, 4_000_000_000)

    if kind == "image":
        ok, notice = await appearance_service.install_image(png_bytes())
    else:
        ok, notice = await appearance_service.install_video(mp4_bytes())

    assert ok is False
    assert "monthly outbound bandwidth limit" in notice.lower()
    assert "nothing was uploaded or changed" in notice.lower()
    assert store.objects == {}
    assert settings_service.appearance_preview_image_key() == ""
    assert policy_store["state"] == {}


@pytest.mark.asyncio
async def test_appearance_upload_still_blocked_by_daily_limit(
    store, monkeypatch, policy_store,
):
    _install_policy(monkeypatch, 3_600_000_000)
    policy_store["state"] = bw._build_state(
        DAY, bw.DAILY_LIMIT_BYTES, MONTH, 0
    )

    ok, notice = await appearance_service.install_video(mp4_bytes())

    assert ok is False
    assert "daily outbound bandwidth limit" in notice.lower()
    assert "nothing was uploaded or changed" in notice.lower()
    assert store.objects == {}
    assert settings_service.appearance_preview_image_key() == ""
    assert policy_store["state"]["monthly"]["bytes"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "overrides",
    [
        {"trusted": False, "measurement_status": "unavailable"},
        {"trusted": False, "measurement_status": "untrusted"},
        {"trusted": True, "measurement_status": "partial", "render_partial": True},
    ],
)
async def test_appearance_upload_fails_closed_on_untrusted_or_partial_measurement(
    store, monkeypatch, policy_store, overrides,
):
    _install_policy(monkeypatch, 3_600_000_000, **overrides)

    ok, notice = await appearance_service.install_video(mp4_bytes())

    assert ok is False
    assert "cannot be verified" in notice.lower()
    assert "nothing was uploaded or changed" in notice.lower()
    assert store.objects == {}
    assert settings_service.appearance_preview_image_key() == ""
    assert policy_store["state"] == {}


@pytest.mark.asyncio
async def test_appearance_upload_fails_closed_when_accounting_write_fails(
    store, monkeypatch, policy_store,
):
    _install_policy(monkeypatch, 3_600_000_000)
    monkeypatch.setattr(bw.repo, "update_field", lambda field, value: False)

    ok, notice = await appearance_service.install_video(mp4_bytes())

    assert ok is False
    assert "accounting is unavailable" in notice.lower()
    assert "nothing was uploaded or changed" in notice.lower()
    assert store.objects == {}
    assert settings_service.appearance_preview_image_key() == ""


@pytest.mark.asyncio
async def test_appearance_upload_keeps_large_transfer_concurrency_limit(
    store, clients, monkeypatch, policy_store,
):
    helper, self_client = clients
    _install_policy(monkeypatch, 3_600_000_000)
    data = mp4_bytes(pad=9 * 1024 * 1024)
    await _install_video(store, data)
    token = bw.acquire_large_transfer_slot("telegram_media", len(data))
    assert token is not None
    try:
        with pytest.raises(bw.OutboundTransferBusyError):
            with bw.appearance_preview_scope():
                with bw.large_transfer_slot("telegram_media", len(data)):
                    pass
        built = await appearance_service.apply_to_inline_results(
            "menu", "", [render("LifeOS", "Choose a category:", [])]
        )
    finally:
        bw.release_large_transfer_slot(token)
    assert isinstance(built[0].send_message, types.InputBotInlineMessageText)
    assert helper.uploaded == []
    assert self_client.sends == []
    assert bw.large_transfers_in_flight() == 0
    assert policy_store["state"]["monthly"]["bytes"] == len(data)
