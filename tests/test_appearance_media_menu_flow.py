"""End-to-end regression coverage for Appearance video panels and Menu flow.

The Telegram and Supabase boundaries are fakes; selection uses the real
appearance input handler and service, references are persisted through the
real document store boundary, and Menu uses the real handler, inline engine,
lifecycle manager, inline sender and callback router. The fake Telegram
clients record every outgoing request and raise if a forbidden Saved Messages
send, forward or relay is ever attempted.
"""
from __future__ import annotations

import asyncio
import json
import struct
from types import SimpleNamespace

import pytest
from telethon import events
from telethon.tl import functions, types

import backend.helper  # noqa: F401 — avoids the diagnostics import cycle
from backend.bot.handlers import appearance, misc
from backend.db import client as db_client
from backend.helper import (
    callback_gate,
    client as helper_client_mod,
    inline_engine,
    inline_sender,
    panels,
)
from backend.helper import lifecycle as lifecycle_mod
from backend.services import (
    appearance_media_refs,
    appearance_service,
    panel_settings_repository,
    settings_service,
)

OWNER = 910001
OTHER = 910002
CHAT = -1009876543210
HELPER_USERNAME = "helper_bot"


def _box(tag: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload) + 8) + tag + payload


def mp4_bytes(pad: int = 16) -> bytes:
    ftyp = _box(b"ftyp", b"isom" + struct.pack(">I", 1) + b"isommp42")
    timescale = 1000
    mvhd = _box(
        b"mvhd",
        b"\x00\x00\x00\x00"
        + struct.pack(">IIII", 0, 0, timescale, 2000)
        + b"\x00" * 80,
    )
    tkhd_payload = bytearray(84)
    tkhd_payload[-8:-4] = struct.pack(">I", 320 << 16)
    tkhd_payload[-4:] = struct.pack(">I", 240 << 16)
    tkhd = _box(b"tkhd", bytes(tkhd_payload))
    hdlr = _box(b"hdlr", b"\x00" * 8 + b"vide" + b"\x00" * 16)
    moov = _box(b"moov", mvhd + _box(b"trak", tkhd + _box(b"mdia", hdlr)))
    return ftyp + moov + _box(b"mdat", b"\x00" * pad)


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


class _DocStore:
    def __init__(self) -> None:
        self.docs: dict[str, str] = {}

    async def read(self, key: str) -> tuple[str | None, bool]:
        return self.docs.get(key), True

    async def write(self, key: str, value: str) -> bool:
        self.docs[key] = value
        return True


class _Bucket:
    def __init__(self) -> None:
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
                "id": f"id-{name}",
                "created_at": "2026-01-01T00:00:00Z",
                "metadata": {"size": len(self.objects[key])},
            })
        return entries


class _Storage:
    def __init__(self, bucket: _Bucket) -> None:
        self.bucket = bucket

    def from_(self, _name):
        return self.bucket


class _DB:
    def __init__(self, bucket: _Bucket) -> None:
        self.storage = _Storage(bucket)


class _Ref:
    def __init__(
        self,
        object_id: int,
        *,
        access_hash: int = 111,
        file_reference: bytes = b"ref",
        mime_type: str = "video/mp4",
        size: int = 0,
        attributes: list | None = None,
    ) -> None:
        self.id = object_id
        self.access_hash = access_hash
        self.file_reference = file_reference
        self.dc_id = 2
        self.mime_type = mime_type
        self.size = size
        self.attributes = attributes or []


class _Media:
    def __init__(self, data: bytes, ref: _Ref) -> None:
        self._bytes = data
        self.document = ref
        self.photo = None


class _PanelMessage:
    def __init__(self, msg_id: int, chat_id: int, *, media=None, buttons=None) -> None:
        self.id = msg_id
        self.chat_id = chat_id
        self.media = media
        self.document = getattr(media, "document", None) if media else None
        self.photo = getattr(media, "photo", None) if media else None
        self.buttons = buttons
        self.text = ""
        self.inline_message_id = ""


class _InlineEvent:
    def __init__(self, client, query: str, sender_id: int, chat_id: int) -> None:
        self.client = client
        self.text = query
        self.query = query
        self.sender_id = sender_id
        self.chat_id = chat_id
        self.answered: list = []
        self.answer_count = 0

    async def answer(self, results, *args, **kwargs):
        payload = list(results or [])
        if (
            self.client.video_answer_failures > 0
            and any(getattr(r, "type", "") == "video" for r in payload)
        ):
            self.client.video_answer_failures -= 1
            raise type("DocumentInvalidError", (Exception,), {})(
                "VIDEO_CONTENT_INVALID"
            )
        self.answer_count += 1
        self.answered = payload
        return True


class _InlineResult:
    def __init__(self, client, result, chat_id: int) -> None:
        self._client = client
        self._result = result
        self._chat_id = chat_id
        self.id = getattr(result, "id", "")
        self.type = getattr(result, "type", "")
        self.document = getattr(result, "document", None)
        self.photo = getattr(result, "photo", None)
        self.content = getattr(result, "content", None)
        self.thumb = getattr(result, "thumb", None)
        self.send_message = getattr(result, "send_message", None)

    async def click(self, chat_id: int):
        self._client.click_calls.append((chat_id, self.type))
        if self.type in ("photo", "video") and self._client.click_failures > 0:
            self._client.click_failures -= 1
            raise RuntimeError("DocumentInvalidError: document invalid")
        self._client.next_msg_id += 1
        media = None
        if self.type == "video" and self.document is not None:
            media = SimpleNamespace(document=self.document, photo=None)
        elif self.type == "photo":
            media = SimpleNamespace(
                document=None,
                photo=SimpleNamespace(content=self.content, thumb=self.thumb),
            )
        message = _PanelMessage(
            self._client.next_msg_id,
            chat_id,
            media=media,
            buttons=getattr(self.send_message, "reply_markup", None),
        )
        message.text = getattr(self.send_message, "message", "") or ""
        self._client.created_messages.append(message)
        self._client.timeline.append("panel_created")
        return message


class _MenuEvent:
    def __init__(self, client, timeline: list, *, sender_id: int = OWNER, chat_id: int = CHAT) -> None:
        self.client = client
        self.timeline = timeline
        self.sender_id = sender_id
        self.chat_id = chat_id
        self.message = SimpleNamespace(id=1)
        self.raw_text = "Menu"
        self.calls: list[tuple] = []
        self.edits: list[tuple[str, object]] = []

    async def delete(self) -> None:
        self.calls.append(("delete", self.chat_id))
        self.timeline.append("delete")

    async def edit(self, text, **kwargs) -> None:
        self.calls.append(("edit", self.chat_id, text))
        self.edits.append((text, kwargs.get("buttons")))


class _MediaEvent:
    def __init__(self, client, data: bytes) -> None:
        self.client = client
        self.sender_id = OWNER
        self.chat_id = CHAT
        self.raw_text = ""
        ref = _Ref(777, mime_type="video/mp4", size=len(data))
        media = _Media(data, ref)
        self.message = SimpleNamespace(id=2, photo=None, document=ref, media=media)


class _SelfClient:
    """Owner client. Forbidden media sends/forwards/relays raise immediately."""

    def __init__(self, owner_id: int, timeline: list) -> None:
        self.owner_id = owner_id
        self.timeline = timeline
        self.handlers: list = []
        self.next_msg_id = 100
        self.deleted: list[tuple] = []
        self.edit_calls: list[dict] = []
        self.inline_calls: list[dict] = []
        self.click_calls: list[tuple[int, str]] = []
        self.created_messages: list[_PanelMessage] = []
        self.forbidden_calls: list[tuple] = []
        self.inline_query_handler = None
        self.inline_error: Exception | None = None
        self.inline_delay = 0.0
        self.click_failures = 0
        self.video_answer_failures = 0
        self.last_inline_event: _InlineEvent | None = None

    def on(self, _builder):
        def _decorator(fn):
            self.handlers.append(fn)
            return fn

        return _decorator

    async def send_file(self, entity, file, **kwargs):
        self.forbidden_calls.append(("send_file", entity))
        raise AssertionError("Appearance must not send media to any chat")

    async def send_message(self, *args, **kwargs):
        self.forbidden_calls.append(("send_message", args))
        raise AssertionError("Appearance must not send a standalone message")

    async def forward_messages(self, entity, message_ids):
        self.forbidden_calls.append(("forward_messages", entity, message_ids))
        raise AssertionError("Appearance must not forward or relay media")

    async def get_messages(self, *args, **kwargs):
        self.forbidden_calls.append(("get_messages", args))
        raise AssertionError("Appearance must not read a Saved Messages copy")

    async def delete_messages(self, chat_id, ids):
        values = [int(item) for item in ids]
        self.deleted.append((int(chat_id), values))

    async def edit_message(self, chat_id, msg_id, message=None, buttons=None, **kwargs):
        self.edit_calls.append({
            "chat_id": chat_id, "msg_id": msg_id,
            "message": message, "buttons": buttons,
        })
        for existing in self.created_messages:
            if existing.chat_id == chat_id and existing.id == msg_id:
                existing.text = message or existing.text
                if buttons is not None:
                    existing.buttons = buttons
        return True

    async def iter_download(self, media, chunk_size=256):
        data = getattr(media, "_bytes", b"")
        for start in range(0, len(data), 64):
            yield data[start:start + 64]

    async def inline_query(self, username, query, entity=None):
        self.inline_calls.append({"username": username, "query": query, "entity": entity})
        if self.inline_delay:
            await asyncio.sleep(self.inline_delay)
        if self.inline_error is not None:
            raise self.inline_error
        handler = self.inline_query_handler
        assert handler is not None
        event = _InlineEvent(self, query, self.owner_id, int(entity or 0))
        await handler(event)
        self.last_inline_event = event
        return [_InlineResult(self, result, int(entity or 0)) for result in event.answered]


class _HelperClient:
    """Helper Bot client: records direct messages.uploadMedia requests only."""

    def __init__(self) -> None:
        self.handlers: list = []
        self.uploaded: list[tuple[str | None, bytes]] = []
        self.requests: list = []
        self.forbidden_calls: list[tuple] = []
        self.deleted: list[tuple] = []
        self.fail_upload = False
        self.doc_id = 9000
        self.documents: dict[int, _Ref] = {}
        self.upload_started = asyncio.Event()
        self.upload_gate: asyncio.Event | None = None

    def on(self, builder):
        def _decorator(fn):
            self.handlers.append((builder, fn))
            return fn

        return _decorator

    def _next_doc(self) -> _Ref:
        self.doc_id += 1
        ref = _Ref(
            self.doc_id,
            access_hash=1000 + self.doc_id,
            file_reference=f"bot-direct-{self.doc_id}".encode(),
        )
        self.documents[ref.id] = ref
        return ref

    async def upload_file(self, file, file_name=None, **kwargs):
        self.upload_started.set()
        if self.upload_gate is not None:
            await self.upload_gate.wait()
        if self.fail_upload:
            raise RuntimeError("helper upload refused")
        data = file.read() if hasattr(file, "read") else bytes(file)
        self.uploaded.append((file_name, data))
        return types.InputFileBig(id=len(self.uploaded), parts=1, name=file_name or "x")

    async def __call__(self, request):
        if not isinstance(request, functions.messages.UploadMediaRequest):
            raise AssertionError(f"unexpected Helper request {type(request).__name__}")
        if not isinstance(request.peer, types.InputPeerEmpty):
            raise AssertionError("bot uploadMedia must use InputPeerEmpty")
        if not isinstance(request.media, types.InputMediaUploadedDocument):
            raise AssertionError("bot uploadMedia must carry a video document")
        if self.fail_upload:
            raise RuntimeError("helper upload refused")
        self.requests.append(request)
        return SimpleNamespace(document=self._next_doc())

    async def get_messages(self, *args, **kwargs):
        self.forbidden_calls.append(("get_messages", args))
        raise AssertionError("Helper must not fetch a relayed Saved Messages copy")

    async def delete_messages(self, chat_id, ids):
        self.deleted.append((chat_id, list(ids)))


class _Click:
    def __init__(self, data: str, query_id: int, *, sender_id: int = OWNER, chat_id: int = CHAT, msg_id: int) -> None:
        self.data = data.encode("utf-8")
        self.sender_id = sender_id
        self.chat_id = chat_id
        self.message_id = msg_id
        self.inline_message_id = None
        self.query = SimpleNamespace(query_id=query_id, msg_id=msg_id)
        self.answer_count = 0
        self.edits: list[tuple[str, object]] = []

    async def answer(self, *args, **kwargs):
        self.answer_count += 1

    async def edit(self, text, buttons=None, **kwargs):
        self.edits.append((text, buttons))


@pytest.fixture
def rig(monkeypatch):
    old_cache = settings_service._cache
    old_loaded = settings_service._loaded
    settings_service._cache = dict(settings_service._DEFAULTS)
    settings_service._cache["appearance_page_overrides"] = {}
    settings_service._loaded = True
    appearance_service.reset_delivery_state()
    callback_gate.reset()
    inline_sender._send_locks.clear()

    row: dict = {}

    def _update(field, value):
        row[field] = value
        return True

    monkeypatch.setattr(panel_settings_repository, "update_field", _update)
    monkeypatch.setattr(
        panel_settings_repository, "load", lambda: dict(row) if row else None
    )
    monkeypatch.setattr(settings_service, "is_auto_close_enabled", lambda: False)
    monkeypatch.setattr(settings_service, "is_reuse_existing_panel", lambda: True)

    doc_store = _DocStore()
    monkeypatch.setattr(db_client, "settings_document_state", doc_store.read)
    monkeypatch.setattr(db_client, "settings_document_write", doc_store.write)
    bucket = _Bucket()
    monkeypatch.setattr(db_client, "get_db", lambda: _DB(bucket))
    monkeypatch.setenv("APPEARANCE_MEDIA_BUCKET", "appearance-assets")

    timeline: list[str] = []
    self_client = _SelfClient(OWNER, timeline)
    helper = _HelperClient()
    monkeypatch.setattr(helper_client_mod, "is_available", lambda: True)
    monkeypatch.setattr(helper_client_mod, "get_client", lambda: helper)
    monkeypatch.setattr(helper_client_mod, "get_bot_username", lambda: HELPER_USERNAME)
    if hasattr(misc, "get_client"):
        monkeypatch.setattr(misc, "get_client", lambda: helper)

    manager = lifecycle_mod.PanelLifecycleManager()
    manager.configure(self_client, OWNER)
    monkeypatch.setattr(inline_sender, "get_lifecycle", lambda: manager)
    monkeypatch.setattr(panels, "get_lifecycle", lambda: manager)

    old_self = inline_engine._self_client
    old_helper_ref = inline_engine._helper_client_ref
    old_username = inline_engine._helper_username
    old_helper_id = inline_engine._helper_id
    old_owner = inline_engine._owner_id
    monkeypatch.setattr(inline_engine, "get_self_client", lambda: self_client)
    monkeypatch.setattr(inline_engine, "get_helper_username", lambda: HELPER_USERNAME)
    monkeypatch.setattr(inline_engine, "get_owner_id", lambda: OWNER)
    inline_engine.set_helper_username(HELPER_USERNAME)
    inline_engine.set_helper_id(1)
    inline_engine.set_owner_id(OWNER)
    inline_engine.set_self_client(self_client)
    inline_engine.set_helper_client_ref(helper)
    inline_engine.register_inline_handler(helper, OWNER)
    panels.register_callback_handlers(helper, OWNER)
    misc.register(self_client, OWNER)
    appearance.register(self_client, OWNER)

    inline_handler = None
    callback_handler = None
    for builder, fn in helper.handlers:
        if isinstance(builder, events.InlineQuery):
            inline_handler = fn
        elif isinstance(builder, events.CallbackQuery):
            callback_handler = fn
    assert inline_handler is not None
    assert callback_handler is not None
    self_client.inline_query_handler = inline_handler
    menu_handler = [
        fn for fn in self_client.handlers
        if getattr(fn, "__name__", "") == "menu_cmd"
    ][-1]

    painted: list = []

    async def _fake_paint(inline_id, view):
        painted.append((inline_id, view))
        return True

    monkeypatch.setattr(appearance, "_paint_input", _fake_paint)

    yield SimpleNamespace(
        doc_store=doc_store,
        bucket=bucket,
        self_client=self_client,
        helper=helper,
        manager=manager,
        menu_handler=menu_handler,
        callback_handler=callback_handler,
        painted=painted,
        timeline=timeline,
    )
    appearance_service.reset_delivery_state()
    inline_engine.set_self_client(old_self)
    inline_engine.set_helper_client_ref(old_helper_ref)
    inline_engine.set_helper_username(old_username)
    inline_engine.set_helper_id(old_helper_id)
    inline_engine.set_owner_id(old_owner)
    settings_service._cache = old_cache
    settings_service._loaded = old_loaded
    inline_sender._send_locks.clear()
    callback_gate.reset()


async def _select_video(rig, data: bytes | None = None):
    data = data or mp4_bytes()
    event = _MediaEvent(rig.self_client, data)
    await appearance._video_input(
        "", CHAT, 2, CHAT, 2, extra="", inline_id="inline-media", event=event
    )
    settings_service.set_appearance_preview_enabled(True)
    return appearance_service.preview_version()


async def _open_menu(rig, *, sender_id: int = OWNER, chat_id: int = CHAT):
    event = _MenuEvent(
        rig.self_client, rig.timeline, sender_id=sender_id, chat_id=chat_id,
    )
    await rig.menu_handler(event)
    return event


def _stored_video(rig) -> dict | None:
    raw = rig.doc_store.docs.get(appearance_media_refs.DOCUMENT_KEY)
    if not raw:
        return None
    return json.loads(raw)["video"]


def _button_data(buttons) -> list[str]:
    out: list[str] = []
    for row in getattr(buttons, "rows", buttons or []):
        for button in getattr(row, "buttons", row):
            data = getattr(button, "data", None)
            if data:
                out.append(data.decode("utf-8") if isinstance(data, bytes) else str(data))
    return out


def _assert_no_forbidden(rig) -> None:
    assert rig.self_client.forbidden_calls == []
    assert rig.helper.forbidden_calls == []
    assert rig.helper.deleted == []


@pytest.mark.asyncio
async def test_selecting_video_prepares_direct_upload_without_saved_messages(rig):
    data = mp4_bytes()
    await _select_video(rig, data)

    # The owner client never sends, forwards or reads anything.
    _assert_no_forbidden(rig)
    # The Helper Bot made one direct upload request (no chat message anywhere).
    assert len(rig.helper.uploaded) == 1
    assert rig.helper.uploaded[0][1] == data
    assert len(rig.helper.requests) == 1
    request = rig.helper.requests[0]
    assert isinstance(request, functions.messages.UploadMediaRequest)
    assert isinstance(request.peer, types.InputPeerEmpty)
    assert isinstance(request.media, types.InputMediaUploadedDocument)

    stored = _stored_video(rig)
    assert stored is not None
    assert stored["version"] == appearance_service.preview_version()
    assert stored["ref"]["id"] in rig.helper.documents
    assert "saved" not in stored
    assert "helper" not in stored
    assert "saved" not in rig.doc_store.docs[appearance_media_refs.DOCUMENT_KEY]
    assert "selected" in rig.painted[-1][1][1].lower()

    # Selecting the same stored video again reuses the prepared reference.
    before_uploads = len(rig.helper.uploaded)
    ok, _notice = await appearance_service.select_image(stored["version"])
    assert ok is True
    assert len(rig.helper.uploaded) == before_uploads
    assert rig.helper.requests == [request]
    _assert_no_forbidden(rig)


@pytest.mark.asyncio
async def test_menu_builds_one_video_panel_message_with_keyboard_in_origin_chat(rig):
    await _select_video(rig)
    stored = _stored_video(rig)
    helper_uploads = len(rig.helper.uploaded)
    helper_requests = list(rig.helper.requests)
    rig.bucket.downloads = 0
    rig.timeline.clear()

    event = await _open_menu(rig)

    assert event.calls == [("delete", CHAT)]
    assert rig.timeline.index("panel_created") < rig.timeline.index("delete")
    assert rig.self_client.inline_calls[0]["entity"] == CHAT
    assert rig.self_client.click_calls[0][0] == CHAT
    assert rig.self_client.click_calls[0][1] == "video"
    assert len(rig.self_client.created_messages) == 1
    message = rig.self_client.created_messages[0]
    assert message.chat_id == CHAT
    assert message.media is not None and message.document is not None
    assert message.media.document.id == stored["ref"]["id"]
    assert message.media.document.access_hash == stored["ref"]["access_hash"]
    assert message.text and "LifeOS" in message.text
    data = _button_data(message.buttons)
    expected = {
        button.data.decode("utf-8")
        for row in misc._build_menu_buttons()
        for button in row
        if getattr(button, "data", None)
    }
    assert expected.issubset(set(data))
    assert "panel:_nav:close" in data

    # The inline result itself is the actual video result with the same
    # keyboard; no separate media message or media work happened in Menu.
    inline_event = rig.self_client.last_inline_event
    assert inline_event is not None
    result = inline_event.answered[0]
    assert isinstance(result, types.InputBotInlineResultDocument)
    assert result.type == "video"
    assert isinstance(result.document, types.InputDocument)
    assert result.document.id == stored["ref"]["id"]
    assert isinstance(result.send_message, types.InputBotInlineMessageMediaAuto)
    assert result.send_message.reply_markup is not None
    assert result.send_message.reply_markup is message.buttons
    assert len(rig.self_client.created_messages) == 1  # one panel, no extra media
    assert len(rig.helper.uploaded) == helper_uploads
    assert rig.helper.requests == helper_requests
    assert rig.bucket.downloads == 0
    _assert_no_forbidden(rig)


@pytest.mark.asyncio
async def test_repeated_and_concurrent_menu_opens_never_duplicate_media(rig):
    await _select_video(rig)
    helper_uploads = len(rig.helper.uploaded)
    helper_requests = list(rig.helper.requests)
    rig.bucket.downloads = 0

    first = await _open_menu(rig)
    assert first.calls == [("delete", CHAT)]
    assert len(rig.self_client.created_messages) == 1
    assert len(rig.self_client.inline_calls) == 1
    panel = rig.self_client.created_messages[0]
    assert panel.media is not None

    events = [_MenuEvent(rig.self_client, rig.timeline) for _ in range(3)]
    await asyncio.gather(*(rig.menu_handler(event) for event in events))

    assert all(event.calls == [("delete", CHAT)] for event in events)
    assert len(rig.self_client.created_messages) == 1
    assert len(rig.self_client.inline_calls) == 1
    assert len(rig.manager.sessions.all_keys()) == 1
    assert rig.self_client.created_messages[0] is panel
    assert panel.media is not None
    assert rig.self_client.edit_calls
    assert len(rig.helper.uploaded) == helper_uploads
    assert rig.helper.requests == helper_requests
    assert rig.bucket.downloads == 0
    assert appearance_service._video_repair_task is None
    _assert_no_forbidden(rig)


@pytest.mark.asyncio
async def test_callbacks_work_on_media_attached_panel(rig):
    await _select_video(rig)
    await _open_menu(rig)
    message = rig.self_client.created_messages[0]
    assert message.media is not None and message.document is not None

    click = _Click("panel:appearance", 9001, msg_id=message.id)
    await rig.callback_handler(click)
    assert click.answer_count == 1
    assert click.edits
    assert "Appearance" in click.edits[-1][0]
    assert click.edits[-1][1]
    assert message.media is not None

    preview = _Click("panel:appearance_preview", 9002, msg_id=message.id)
    await rig.callback_handler(preview)
    assert preview.answer_count == 1
    assert preview.edits
    assert "Preview Image & Video" in preview.edits[-1][0]
    assert message.media is not None

    stranger = _Click(
        "panel:appearance", 9003, sender_id=OTHER, msg_id=message.id,
    )
    await rig.callback_handler(stranger)
    assert stranger.answer_count == 1
    assert stranger.edits == []

    wrong_chat = _Click(
        "panel:appearance", 9004, chat_id=CHAT + 1, msg_id=message.id,
    )
    await rig.callback_handler(wrong_chat)
    assert wrong_chat.answer_count == 1
    assert wrong_chat.edits == []
    _assert_no_forbidden(rig)


@pytest.mark.asyncio
async def test_restart_loads_persisted_helper_reference_and_keeps_preview(rig):
    await _select_video(rig)
    stored = _stored_video(rig)
    helper_uploads = len(rig.helper.uploaded)
    rig.manager.sessions.clear_all()

    # New process: only the persisted Helper reference remains.
    appearance_service.reset_delivery_state()
    assert await appearance_service.load_video_refs(force=True) is True
    event = await _open_menu(rig)

    assert event.calls == [("delete", CHAT)]
    assert len(rig.self_client.created_messages) == 1
    panel = rig.self_client.created_messages[0]
    assert panel.media is not None and panel.document is not None
    assert panel.media.document.id == stored["ref"]["id"]
    assert panel.media.document.access_hash == stored["ref"]["access_hash"]
    assert panel.media.document.file_reference
    assert len(rig.helper.uploaded) == helper_uploads
    assert len(rig.helper.requests) == helper_uploads
    _assert_no_forbidden(rig)


@pytest.mark.asyncio
async def test_restart_without_reference_shows_bounded_error_and_recovers_directly(rig):
    await _select_video(rig)
    rig.doc_store.docs.clear()
    rig.helper.uploaded.clear()
    rig.helper.requests.clear()
    rig.manager.sessions.clear_all()
    appearance_service.reset_delivery_state()
    assert await appearance_service.load_video_refs(force=True) is False

    event = await _open_menu(rig)
    assert event.calls == [("delete", CHAT)]
    panel = rig.self_client.created_messages[0]
    assert panel.media is None
    assert panel.buttons is not None
    assert "Video preview is not attached" in panel.text
    assert rig.helper.uploaded == []
    assert appearance_service._video_repair_task is None  # Menu did not upload
    _assert_no_forbidden(rig)

    # Explicit preparation outside Menu refreshes directly, without messages.
    assert await appearance_service.prepare_video_delivery() is True
    assert len(rig.helper.uploaded) == 1
    refreshed = _stored_video(rig)
    assert refreshed and refreshed["ref"]["id"]

    event = await _open_menu(rig)
    assert event.calls == [("delete", CHAT)]
    assert len(rig.self_client.created_messages) == 2
    media_panel = rig.self_client.created_messages[-1]
    assert media_panel.media is not None
    assert media_panel.media.document.id == refreshed["ref"]["id"]
    assert any(ids == [panel.id] for _chat, ids in rig.self_client.deleted)
    _assert_no_forbidden(rig)


@pytest.mark.asyncio
async def test_rejected_inline_video_result_refreshes_directly_without_chat_message(rig):
    await _select_video(rig)
    rig.helper.uploaded.clear()
    rig.helper.requests.clear()
    rig.self_client.video_answer_failures = 1

    event = await _open_menu(rig)
    assert event.calls == [("delete", CHAT)]
    panel = rig.self_client.created_messages[0]
    assert panel.media is None  # Telegram refused the video result
    assert panel.buttons is not None
    assert "Video preview is not attached" in panel.text
    # The inline query itself did not wait for a new upload.
    assert rig.helper.uploaded == []
    refresh_task = appearance_service._video_repair_task
    assert refresh_task is not None
    await refresh_task
    assert len(rig.helper.uploaded) == 1
    refreshed = _stored_video(rig)
    assert refreshed and refreshed["ref"]["id"]

    event = await _open_menu(rig)
    assert event.calls == [("delete", CHAT)]
    assert len(rig.self_client.created_messages) == 2
    media_panel = rig.self_client.created_messages[-1]
    assert media_panel.media is not None
    assert media_panel.media.document.id == refreshed["ref"]["id"]
    assert any(ids == [panel.id] for _chat, ids in rig.self_client.deleted)
    _assert_no_forbidden(rig)


@pytest.mark.asyncio
async def test_rejected_media_click_retries_with_bounded_error_and_refreshes_directly(rig):
    await _select_video(rig)
    rig.helper.uploaded.clear()
    rig.helper.requests.clear()
    rig.self_client.click_failures = 1

    event = await _open_menu(rig)
    assert event.calls == [("delete", CHAT)]
    assert len(rig.self_client.created_messages) == 1
    panel = rig.self_client.created_messages[0]
    assert panel.media is None
    assert "Video preview is not attached" in panel.text
    assert rig.self_client.click_calls == [(CHAT, "video"), (CHAT, "article")]
    assert rig.helper.uploaded == []
    refresh_task = appearance_service._video_repair_task
    assert refresh_task is not None
    await refresh_task
    assert len(rig.helper.uploaded) == 1
    refreshed = _stored_video(rig)

    await _open_menu(rig)
    assert len(rig.self_client.created_messages) == 2
    media_panel = rig.self_client.created_messages[-1]
    assert media_panel.media is not None
    assert media_panel.media.document.id == refreshed["ref"]["id"]
    _assert_no_forbidden(rig)


@pytest.mark.asyncio
async def test_slow_media_preparation_never_blocks_inline_query_response(rig):
    await _select_video(rig)
    rig.helper.uploaded.clear()
    rig.helper.requests.clear()
    rig.helper.upload_started.clear()
    rig.helper.upload_gate = asyncio.Event()
    appearance_service.invalidate_video_delivery()

    preparation = asyncio.create_task(appearance_service.prepare_video_delivery())
    await asyncio.wait_for(rig.helper.upload_started.wait(), timeout=1)

    # While the direct upload is still blocked, the inline query answers
    # promptly with a bounded error; it never waits for or starts the upload.
    started = asyncio.get_running_loop().time()
    inline_event = _InlineEvent(rig.self_client, "menu", OWNER, CHAT)
    await asyncio.wait_for(rig.self_client.inline_query_handler(inline_event), timeout=0.5)
    elapsed = asyncio.get_running_loop().time() - started
    assert elapsed < 0.5
    assert inline_event.answered
    result = inline_event.answered[0]
    assert isinstance(result.send_message, types.InputBotInlineMessageText)
    assert "Video preview is not attached" in result.send_message.message
    assert result.send_message.reply_markup is not None
    assert rig.helper.requests == []  # uploadMedia not reached yet
    assert rig.self_client.forbidden_calls == []

    rig.helper.upload_gate.set()
    assert await asyncio.wait_for(preparation, timeout=1) is True
    assert len(rig.helper.requests) == 1
    refreshed = _stored_video(rig)

    await _open_menu(rig)
    media_panel = rig.self_client.created_messages[-1]
    assert media_panel.media is not None
    assert media_panel.media.document.id == refreshed["ref"]["id"]
    _assert_no_forbidden(rig)


@pytest.mark.asyncio
async def test_image_preview_remains_photo_result_with_keyboard_and_no_saved_messages(
    rig, monkeypatch,
):
    monkeypatch.setenv("PUBLIC_BASE_URL", "https://example.test")
    ok, notice = await appearance_service.install_image(png_bytes(), "image/png")
    assert ok is True, notice
    assert settings_service.set_appearance_preview_enabled(True) is True

    await _open_menu(rig)
    assert len(rig.self_client.created_messages) == 1
    panel = rig.self_client.created_messages[0]
    assert panel.photo is not None
    assert panel.buttons is not None
    inline_event = rig.self_client.last_inline_event
    result = inline_event.answered[0]
    assert result.type == "photo"
    assert isinstance(result.content, types.InputWebDocument)
    assert isinstance(result.thumb, types.InputWebDocument)
    assert isinstance(result.send_message, types.InputBotInlineMessageMediaAuto)
    assert result.send_message.reply_markup is not None
    assert not rig.helper.uploaded
    _assert_no_forbidden(rig)


@pytest.mark.asyncio
async def test_changing_selection_replaces_stale_panel_with_new_direct_upload(rig):
    await _select_video(rig, mp4_bytes(pad=16))
    await _open_menu(rig)
    old_panel = rig.self_client.created_messages[0]
    old_stored = _stored_video(rig)

    await _select_video(rig, mp4_bytes(pad=4096))
    stored = _stored_video(rig)
    assert stored["ref"]["id"] != old_stored["ref"]["id"]
    assert len(rig.helper.uploaded) == 2
    assert len(rig.helper.requests) == 2
    _assert_no_forbidden(rig)

    event = await _open_menu(rig)
    assert event.calls == [("delete", CHAT)]
    assert len(rig.self_client.created_messages) == 2
    new_panel = rig.self_client.created_messages[-1]
    assert new_panel.id != old_panel.id
    assert new_panel.media is not None
    assert new_panel.media.document.id == stored["ref"]["id"]
    assert any(ids == [old_panel.id] for _chat, ids in rig.self_client.deleted)
    _assert_no_forbidden(rig)


@pytest.mark.asyncio
async def test_failed_preparation_after_selection_never_shows_old_media(rig):
    await _select_video(rig, mp4_bytes(pad=16))
    old_stored = _stored_video(rig)
    rig.helper.fail_upload = True

    await _select_video(rig, mp4_bytes(pad=4096))
    new_stored = _stored_video(rig)
    assert new_stored is None  # old reference was discarded on selection
    assert "Video preview is not attached" in rig.painted[-1][1][1]
    assert old_stored is not None
    rig.helper.uploaded.clear()
    rig.helper.requests.clear()

    event = await _open_menu(rig)
    assert event.calls == [("delete", CHAT)]
    message = rig.self_client.created_messages[0]
    assert message.media is None and message.document is None
    assert message.buttons is not None
    assert "Video preview is not attached" in message.text
    assert rig.helper.uploaded == []  # Menu did not upload or retry
    _assert_no_forbidden(rig)

    rig.helper.fail_upload = False
    assert await appearance_service.prepare_video_delivery() is True
    recovered = _stored_video(rig)
    assert recovered and recovered["ref"]["id"] != old_stored["ref"]["id"]
    await _open_menu(rig)
    media_panel = rig.self_client.created_messages[-1]
    assert media_panel.media is not None
    assert media_panel.media.document.id == recovered["ref"]["id"]
    _assert_no_forbidden(rig)


@pytest.mark.asyncio
async def test_stale_scheduled_persist_cannot_overwrite_newer_reference(rig, monkeypatch):
    await _select_video(rig)
    stored = _stored_video(rig)
    started = asyncio.Event()
    release = asyncio.Event()
    writes: list[dict | None] = []
    original_write = rig.doc_store.write

    async def controlled_write(key, value):
        video = json.loads(value).get("video")
        writes.append(video)
        if len(writes) == 1:
            started.set()
            await release.wait()
        return await original_write(key, value)

    monkeypatch.setattr(
        appearance_media_refs.db_client, "settings_document_write", controlled_write,
    )
    appearance_service.invalidate_video_delivery()
    await asyncio.wait_for(started.wait(), timeout=1)

    new_ref = {"id": 424242, "access_hash": 777, "file_reference": "bmV3"}
    await appearance_media_refs.store(stored["version"], stored["key"], ref=new_ref)
    release.set()
    for _ in range(50):
        await asyncio.sleep(0.01)
        final = _stored_video(rig)
        if final and final.get("ref", {}).get("id") == 424242:
            break
    final = _stored_video(rig)
    assert final["ref"]["id"] == 424242
    assert "saved" not in final
    assert len(writes) >= 3  # old snapshot, new state, then newest state after stale write


@pytest.mark.asyncio
async def test_legacy_saved_messages_reference_is_never_used(rig):
    await _select_video(rig)
    rig.helper.uploaded.clear()
    rig.helper.requests.clear()
    stored = _stored_video(rig)
    legacy = {
        "version": 1,
        "video": {
            "version": stored["version"],
            "key": stored["key"],
            "kind": "video",
            "saved": {
                "msg_id": 555,
                "ref": {"id": 555, "access_hash": 555, "file_reference": "c2F2ZWQ="},
            },
            "helper": {
                "ref": {"id": 777, "access_hash": 777, "file_reference": "aGVscGVy"},
            },
            "updated_at": "2026-01-01T00:00:00+00:00",
        },
    }
    rig.doc_store.docs[appearance_media_refs.DOCUMENT_KEY] = json.dumps(legacy)
    rig.manager.sessions.clear_all()
    appearance_service.reset_delivery_state()
    assert await appearance_service.load_video_refs(force=True) is True
    await _open_menu(rig)
    panel = rig.self_client.created_messages[0]
    assert panel.media is not None
    assert panel.media.document.id == 777  # Helper ref only, never saved id 555
    _assert_no_forbidden(rig)

    # A legacy document with only a Saved Messages reference is not usable.
    legacy["video"].pop("helper")
    rig.doc_store.docs[appearance_media_refs.DOCUMENT_KEY] = json.dumps(legacy)
    rig.manager.sessions.clear_all()
    appearance_service.reset_delivery_state()
    assert await appearance_service.load_video_refs(force=True) is False
    await _open_menu(rig)
    fallback = rig.self_client.created_messages[-1]
    assert fallback.media is None
    assert "Video preview is not attached" in fallback.text
    assert rig.helper.uploaded == []
    _assert_no_forbidden(rig)


@pytest.mark.asyncio
async def test_failed_panel_creation_keeps_menu_command_and_shows_fallback(rig):
    await _select_video(rig)
    rig.helper.uploaded.clear()
    rig.helper.requests.clear()
    rig.self_client.inline_error = RuntimeError("inline query failed")

    event = await _open_menu(rig)

    assert not any(call[0] == "delete" for call in event.calls)
    assert len(event.edits) == 1
    text, buttons = event.edits[0]
    assert "LifeOS" in text
    assert "Panel could not open" in text
    assert buttons is not None
    assert rig.self_client.created_messages == []
    assert rig.helper.uploaded == []
    assert rig.helper.requests == []
    _assert_no_forbidden(rig)


@pytest.mark.asyncio
async def test_no_old_saved_messages_relay_path_exists_or_is_reachable(rig):
    for name in (
        "_save_video_to_saved_messages",
        "_await_relay_document",
        "_download_saved_video",
        "_prepare_video_telegram_file_id",
        "_SAVED_VIDEO_MESSAGES",
        "VIDEO_DELIVERY_TELEGRAM_FILE_ID",
        "video_delivery_order",
    ):
        assert not hasattr(appearance_service, name), name
    for name in ("saved_for", "store_saved", "helper_document_for", "_drop_helper"):
        assert not hasattr(appearance_media_refs, name), name

    await _select_video(rig)
    await _open_menu(rig)
    panel = rig.self_client.created_messages[0]
    # Preview panel, toggle off/on and select action all stay relay-free.
    for index, data in enumerate(
        ("panel:appearance_preview", "action:appearance_toggle_preview",
         "action:appearance_toggle_preview"),
        start=1,
    ):
        click = _Click(data, 9100 + index, msg_id=panel.id)
        await rig.callback_handler(click)
        assert click.answer_count == 1
        assert click.edits
    _assert_no_forbidden(rig)
    stored = _stored_video(rig)
    assert stored is not None and "saved" not in stored
    assert "saved" not in rig.doc_store.docs[appearance_media_refs.DOCUMENT_KEY]
