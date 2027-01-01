"""Per-chat AI interaction modes — storage, delivery safety and callbacks.

No live Telegram is used. Covers the durable ``bot_settings`` documents,
Helper-Bot transport ordering, prompt preservation, exact chat/message
binding, source buttons from real result records, hybrid/edit behavior and
chat-bound idempotent callbacks through the existing registries.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telethon import utils as tl_utils
from telethon.tl import types as tl_types

from backend.ai import chat_interaction, chat_modes, content_language
from backend.ai.engine.result import EngineResult
from backend.bot.handlers import ai_chat_mode
from backend.db import client as db_client
from backend.helper import inline_engine, panels as panels_mod
from backend.helper import lifecycle as lifecycle_mod
from backend.helper import client as helper_client_mod
def _flat_buttons(rows) -> list:
    """Normalize raw builder rows and built KeyboardButtonRow lists."""
    out = []
    for row in rows or []:
        items = getattr(row, "buttons", None)
        if items is None:
            if hasattr(row, "data") or hasattr(row, "url"):
                items = [row]
            elif isinstance(row, (list, tuple)):
                items = row
            else:
                try:
                    items = list(row)
                except TypeError:
                    items = []
        out.extend(items)
    return out


def _button_urls(rows) -> list[str]:
    return [
        str(getattr(button, "url", "") or "")
        for button in _flat_buttons(rows)
        if getattr(button, "url", "")
    ]


def _button_texts(rows) -> list[str]:
    return [
        str(getattr(button, "text", "") or "")
        for button in _flat_buttons(rows)
    ]


def _button_rows(rows) -> list[list[str]]:
    out: list[list[str]] = []
    for row in rows or []:
        items = getattr(row, "buttons", None)
        if items is None:
            if isinstance(row, (list, tuple)):
                items = row
            else:
                items = [row]
        out.append([str(getattr(button, "text", "") or "") for button in items])
    return out


def _button_data(rows) -> list[str]:
    result = []
    for button in _flat_buttons(rows):
        raw = getattr(button, "data", b"")
        if isinstance(raw, bytes):
            result.append(raw.decode("utf-8", "replace"))
        else:
            result.append(str(raw or ""))
    return result

def _assert_compact_answer_keyboard(buttons, request_id: str) -> None:
    """Every Replace edit must carry the explicit native 3+2 keyboard."""
    assert buttons is not None, "inline edit must include reply_markup"
    rows = _button_rows(buttons)
    assert [len(row) for row in rows] == [3, 2]
    assert "Sources" in rows[0][0]
    assert "Continue Search" in rows[0][1]
    assert "Answer Is Wrong" in rows[0][2]
    assert "Chat mode" in rows[1][0]
    assert "Dismiss" in rows[1][1]
    assert _button_data(buttons) == [
        f"action:ai_reply_sources:{request_id}:0",
        f"action:ai_reply_continue:{request_id}",
        f"action:ai_reply_wrong:{request_id}",
        f"action:ai_reply_view:{request_id}:modes",
        f"action:ai_reply_close:{request_id}",
    ]

OWNER = 777
CHAT = -1001234567890
OTHER_CHAT = -1009999999999
MSG = 42
PROMPT = "Explain the attached result and keep this full prompt somewhere safe.\nSecond line."


class _Store:
    def __init__(self):
        self.docs: dict[str, str] = {}
        self.readable = True
        self.write_ok = True
        self.fail_keys: set[str] = set()
        self.writes: list[tuple[str, str]] = []
        self.events: list[str] = []

    async def read(self, key: str):
        return self.docs.get(key), self.readable

    async def write(self, key: str, value: str) -> bool:
        self.events.append(f"write:{key}")
        if not self.write_ok or key in self.fail_keys:
            return False
        self.docs[key] = value
        self.writes.append((key, value))
        return True


class _HelperClient:
    def __init__(self, events: list[str] | None = None):
        self.connected = True
        self._next_id = 5000
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.inline_edits: list[dict] = []
        self.deleted: list[tuple[int, list[int]]] = []
        self.deleted_peers: list[tuple[object, list[int]]] = []
        self.fail_send = False
        self.fail_edit = False
        self.fail_inline_edit = False
        self.fail_delete = False
        self.send_exception: BaseException | None = None
        self.edit_exception: BaseException | None = None
        self.inline_edit_exception: BaseException | None = None
        self.delete_exception: BaseException | None = None
        self.events = events if events is not None else []

    @staticmethod
    def _resolve_peer(peer):
        """Mimic Telethon: a raw supergroup id fails without an entity cache."""
        if isinstance(peer, tl_types.InputPeerChannel):
            marked = tl_utils.get_peer_id(tl_types.PeerChannel(peer.channel_id))
            return marked, peer
        if isinstance(peer, tl_types.InputPeerChat):
            return -peer.chat_id, peer
        if isinstance(peer, tl_types.InputPeerUser):
            return peer.user_id, peer
        if isinstance(peer, int) and not isinstance(peer, bool):
            real_id, peer_type = tl_utils.resolve_id(peer)
            if peer_type is tl_types.PeerChannel:
                raise ValueError(
                    "Could not find the input entity for "
                    f"PeerChannel(channel_id={real_id})"
                )
            return peer, peer
        return peer, peer

    async def send_message(self, peer, text, buttons=None):
        if self.send_exception is not None:
            raise self.send_exception
        if self.fail_send:
            raise RuntimeError("helper send failed")
        chat_id, peer = self._resolve_peer(peer)
        self.events.append("helper_send")
        self._next_id += 1
        item = {
            "id": self._next_id, "chat_id": chat_id, "peer": peer,
            "text": text, "buttons": buttons,
        }
        self.sent.append(item)
        return SimpleNamespace(id=item["id"], chat_id=chat_id)

    async def edit_message(self, peer, msg_id=None, text=None, buttons=None, **kwargs):
        if isinstance(
            peer,
            (tl_types.InputBotInlineMessageID, tl_types.InputBotInlineMessageID64),
        ):
            if self.inline_edit_exception is not None:
                raise self.inline_edit_exception
            if self.fail_inline_edit:
                raise RuntimeError("helper inline edit failed")
            body = text if text is not None else msg_id
            self.events.append("helper_inline_edit")
            self.inline_edits.append({
                "inline_id": peer,
                "message_id": inline_engine.inline_message_message_id(peer),
                "text": body, "buttons": buttons,
                "link_preview": kwargs.get("link_preview"),
                "formatting_entities": kwargs.get("formatting_entities"),
            })
            return True
        if self.edit_exception is not None:
            raise self.edit_exception
        if self.fail_edit:
            raise RuntimeError("helper edit failed")
        chat_id, peer = self._resolve_peer(peer)
        self.events.append("helper_edit")
        self.edits.append({
            "chat_id": chat_id, "peer": peer, "message_id": msg_id,
            "text": text, "buttons": buttons,
            "link_preview": kwargs.get("link_preview"),
            "formatting_entities": kwargs.get("formatting_entities"),
        })

    async def delete_messages(self, peer, ids):
        if self.delete_exception is not None:
            raise self.delete_exception
        if self.fail_delete:
            raise RuntimeError("helper delete failed")
        chat_id, peer = self._resolve_peer(peer)
        self.events.append("helper_delete")
        self.deleted.append((chat_id, list(ids)))
        self.deleted_peers.append((peer, list(ids)))


class _SelfClient:
    def __init__(self, events: list[str] | None = None):
        self._next_id = 8000
        self.deleted: list[tuple[int, list[int]]] = []
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.inline_sent: list[dict] = []
        self.events = events if events is not None else []

    async def delete_messages(self, chat_id, ids):
        self.events.append("delete_original")
        self.deleted.append((chat_id, list(ids)))

    async def edit_message(self, chat_id, msg_id, text=None, *, message=None, buttons=None, **kwargs):
        body = text if text is not None else message
        self.events.append("self_edit")
        self.edits.append({
            "chat_id": chat_id, "message_id": msg_id,
            "text": body, "buttons": buttons,
        })
        return SimpleNamespace(id=msg_id, chat_id=chat_id)

    async def send_message(self, chat_id, text):
        self._next_id += 1
        item = {"id": self._next_id, "chat_id": chat_id, "text": text}
        self.sent.append(item)
        return SimpleNamespace(id=item["id"])


class _Event:
    def __init__(self, chat_id=CHAT, message_id=MSG, events=None, inline_id=None):
        self.chat_id = chat_id
        self.message = SimpleNamespace(id=message_id)
        if inline_id is not None:
            self.query = SimpleNamespace(msg_id=inline_id)
        self.chat = SimpleNamespace(title="Test Chat", username="")
        self.edits: list = []
        self.edit_calls: list[dict] = []
        self.replies: list = []
        self.reply_calls: list[dict] = []
        self.reply_ids: list[int] = []
        self.deleted = 0
        self.events = events if events is not None else []
        self._reply_next = 9000

    async def edit(self, text=None, buttons=None, **kwargs):
        self.edits.append(text)
        self.edit_calls.append({"text": text, "buttons": buttons, **kwargs})
        if text and isinstance(text, str):
            self.events.append("original_edit")

    async def reply(self, text=None, buttons=None, **kwargs):
        self.replies.append(text)
        self.reply_calls.append({"text": text, "buttons": buttons, **kwargs})
        self._reply_next += 1
        self.reply_ids.append(self._reply_next)
        self.events.append("original_reply")
        return SimpleNamespace(id=self._reply_next)

    async def delete(self):
        self.deleted += 1
        self.events.append("original_delete_event")


class _Engine:
    def __init__(self, result):
        self._result = result
        pm = MagicMock()
        pm.get_active_name.return_value = "dummy"
        pm.get_active.return_value = MagicMock(config=MagicMock(default_model="dummy"))
        self.provider_manager = pm

    async def execute(self, request, status_callback=None):
        if status_callback is not None:
            await status_callback("Working...")
        return self._result


class _FollowupEngine:
    def __init__(self, results=None, *, hold=None, order=None):
        self.results = list(results or [])
        self.requests: list = []
        self.calls = 0
        self.hold = hold
        self.order = order
        self.started = asyncio.Event()
        pm = MagicMock()
        pm.get_active_name.return_value = "dummy"
        pm.get_active.return_value = MagicMock(config=MagicMock(default_model="dummy"))
        self.provider_manager = pm

    async def execute(self, request, status_callback=None):
        self.calls += 1
        self.requests.append(request)
        if self.order is not None:
            self.order.append("engine")
        self.started.set()
        if status_callback is not None:
            await status_callback("Searching the web...")
        if self.hold is not None:
            await self.hold.wait()
        if self.results:
            return self.results.pop(0)
        return _web_result("Follow-up answer")


class _CallbackClient:
    def __init__(self):
        self.handlers: dict = {}

    def on(self, builder):
        def decorator(func):
            self.handlers[type(builder).__name__] = func
            return func

        return decorator


_QUERY_IDS = itertools.count(1000)


class _InlineRouterEvent:
    """Minimal inline callback event for the real callback router."""

    def __init__(self, data: str, panel_id: int, *, order=None):
        self.data = data.encode("utf-8")
        self.sender_id = OWNER
        self.chat_id = 0
        self.message_id = panel_id
        self.query = SimpleNamespace(
            msg_id=_inline_id_for(panel_id), query_id=next(_QUERY_IDS),
        )
        self.order = order if order is not None else []
        self.answered = 0
        self.edits: list = []
        self.edit_calls: list = []

    async def answer(self, *args, **kwargs):
        self.answered += 1
        self.order.append("answer")

    async def edit(self, text=None, buttons=None, **kwargs):
        self.edits.append(text)
        self.edit_calls.append({"text": text, "buttons": buttons, **kwargs})
        self.order.append("edit")


async def _wait_followups(request_id: str | None = None, timeout: float = 2.0) -> None:
    async def _ready() -> None:
        while True:
            pending_ids = (
                {request_id} if request_id is not None
                else set(chat_interaction._followups_inflight)
            )
            tasks = [
                task for rid, task in chat_interaction._followup_tasks.items()
                if not task.done() and (request_id is None or rid == request_id)
            ]
            pending_ids = {
                rid for rid in pending_ids
                if rid in chat_interaction._followups_inflight
            }
            if not pending_ids and not tasks:
                return
            await asyncio.sleep(0)

    await asyncio.wait_for(_ready(), timeout=timeout)


async def _click_callback_payload(data: str, panel_id: int, *, order=None):
    from backend.helper import panels as panels_module

    client = _CallbackClient()
    panels_module.register_callback_handlers(client, OWNER)
    event = _InlineRouterEvent(data, panel_id, order=order)
    await client.handlers["CallbackQuery"](event)
    return event


def _install_followup_engine(monkeypatch, engine) -> None:
    import backend.bot.handlers.ai_unified as ai_unified

    monkeypatch.setattr(ai_unified, "_engine", engine)
    monkeypatch.setattr(ai_unified, "_restore_config", AsyncMock(return_value=None))


def _inline_id_for(msg_id: int, *, dc_id: int = 2, owner: int = CHAT, access_hash: int = 987654321):
    return tl_types.InputBotInlineMessageID64(
        dc_id=dc_id, owner_id=owner, id=msg_id, access_hash=access_hash,
    )


def _install_inline_trigger(monkeypatch, *, deliver=True, inline_id_factory=None):
    async def fake_trigger(self_client, chat_id, query):
        panel_id, _sep, extra = str(query).partition(":")
        if panel_id != "ai_replace":
            return False, chat_id, 0, ""
        builder = inline_engine.get_inline_builder("ai_replace")
        results = await builder(None, extra) if builder is not None else []
        self_client._next_id += 1
        msg_id = self_client._next_id
        send = getattr(results[0], "send_message", None) if results else None
        markup = getattr(send, "reply_markup", None) if send is not None else None
        rows = list(getattr(markup, "rows", None) or []) if markup is not None else []
        entry = {
            "chat_id": chat_id, "id": msg_id,
            "text": getattr(send, "message", "") if send is not None else "",
            "buttons": rows, "query": query,
        }
        self_client.inline_sent.append(entry)
        self_client.events.append("inline_panel_send")
        if deliver:
            inline_obj = (
                inline_id_factory(msg_id) if inline_id_factory is not None
                else _inline_id_for(msg_id)
            )
            if inline_obj is not None:
                inline_engine.handle_bot_inline_send(
                    tl_types.UpdateBotInlineSend(
                        user_id=OWNER, query=query, id="0", msg_id=inline_obj,
                    )
                )
        return True, chat_id, msg_id, ""

    monkeypatch.setattr(inline_engine, "trigger", fake_trigger)


@pytest.fixture(autouse=True)
def _state(monkeypatch):
    store = _Store()
    monkeypatch.setattr(db_client, "settings_document_state", store.read)
    monkeypatch.setattr(db_client, "settings_document_write", store.write)
    old_owner = inline_engine.get_owner_id()
    inline_engine.set_owner_id(OWNER)
    chat_modes.reset_for_tests()
    chat_interaction.reset_for_tests()
    content_language.reset_for_tests()
    from backend.telegram_api import auto_delete
    auto_delete.reset_cache_for_tests()
    chat_interaction._last_self_client = None
    monkeypatch.setattr(chat_interaction, "INLINE_ID_WAIT_S", 0.1)
    lifecycle_mod.get_lifecycle().sessions.clear_all()
    panels_mod.get_lifecycle().sessions.clear_all()
    ai_chat_mode.register(None, OWNER)
    _install_inline_trigger(monkeypatch)
    try:
        from backend.ai.context.reply_resolver import get_resolver
        get_resolver().clear()
    except Exception:
        pass
    yield store
    inline_engine.set_owner_id(old_owner)
    chat_modes.reset_for_tests()
    chat_interaction.reset_for_tests()
    content_language.reset_for_tests()
    from backend.telegram_api import auto_delete
    auto_delete.reset_cache_for_tests()
    chat_interaction._last_self_client = None
    lifecycle_mod.get_lifecycle().sessions.clear_all()
    panels_mod.get_lifecycle().sessions.clear_all()


def _install_helper(monkeypatch, helper):
    monkeypatch.setattr(helper_client_mod, "get_client", lambda: helper)


def _web_result(text="Answer body", **metadata):
    tool_results = [
        {
            "tool_name": "web_search",
            "success": True,
            "data": {
                "results": [
                    {"title": "Source A", "url": "https://example.com/a"},
                    {"title": "Bad", "url": "javascript:alert(1)"},
                    {"title": "Source B", "url": "https://example.org/b"},
                    {"title": "Duplicate", "url": "https://example.com/a"},
                ],
            },
        },
        {
            "tool_name": "web_fetch",
            "success": True,
            "data": {
                "url": "https://fetched.example/page",
                "final_url": "https://fetched.example/final",
                "title": "Fetched Page",
            },
        },
    ]
    meta = {"tool_results": tool_results}
    meta.update(metadata)
    return EngineResult(
        success=True, provider="dummy", model="dummy", response=text, metadata=meta,
    )


def _install_timer(monkeypatch, state: str, period: int | None = None):
    """Inject one chat timer lookup result for mode-resolution tests."""
    from backend.telegram_api import auto_delete

    async def fake_get_chat_auto_delete(client, chat_id, *, peer=None):
        return auto_delete.AutoDeleteInfo(state, period)

    monkeypatch.setattr(auto_delete, "get_chat_auto_delete", fake_get_chat_auto_delete)
    auto_delete.reset_cache_for_tests()


async def _drive_execute(monkeypatch, result, *, mode, helper=None, event=None,
                         client=None, prompt=PROMPT, engine=None):
    import backend.bot.handlers.ai_unified as ai_unified

    store = _Store()
    monkeypatch.setattr(db_client, "settings_document_state", store.read)
    monkeypatch.setattr(db_client, "settings_document_write", store.write)
    chat_modes.reset_for_tests()
    chat_interaction.reset_for_tests()
    # The chat timer selects the mode: disabled -> Replace, any active timer
    # -> Default/Edit, unknown -> Default/Edit. Legacy "hybrid" callers map to
    # the Default/Edit path.
    if mode == "replace":
        _install_timer(monkeypatch, "disabled", 0)
    else:
        _install_timer(monkeypatch, "active", 7 * 24 * 60 * 60)
    _install_helper(monkeypatch, helper)
    event = event or _Event()
    client = client or _SelfClient()
    fake_engine = engine or _Engine(result)
    monkeypatch.setattr(ai_unified, "_engine", fake_engine)
    monkeypatch.setattr(ai_unified, "_restore_config", AsyncMock(return_value=None))
    monkeypatch.setattr(ai_unified, "_load_telegram_chat_context", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "backend.ai.config_store.record_request", AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "backend.runtime.task_guard.guarded_create_task",
        lambda coro, **kw: coro.close(),
    )
    await ai_unified._execute_ai(
        event, owner_id=OWNER, prompt_text=prompt, trigger_word="Nova",
        tz_str="UTC", client=client,
    )
    return event, client, fake_engine, store


# ── settings persistence and resolution ────────────────────────────────────


@pytest.mark.asyncio
async def test_unknown_or_missing_timer_falls_back_to_edit(_state):
    info = await chat_modes.resolve_mode(CHAT)
    assert info["mode"] == "edit"
    assert info["source"] == "auto_fallback"
    assert info["timer_state"] == "unknown"


@pytest.mark.asyncio
async def test_legacy_saved_document_is_read_without_rewriting_or_selecting(
    monkeypatch, _state,
):
    legacy = json.dumps({
        "schema_version": 1,
        "default": "hybrid",
        "chats": {
            str(CHAT): {"mode": "hybrid", "title": "Team Chat"},
            str(OTHER_CHAT): {"mode": "replace", "title": "Other"},
        },
    })
    _state.docs[chat_modes.DOCUMENT_KEY] = legacy
    loaded = await chat_modes.load()
    # Obsolete hybrid entries are ignored safely; the stored document is untouched.
    assert loaded["default"] == "edit"
    assert str(CHAT) not in loaded["chats"]
    assert loaded["chats"][str(OTHER_CHAT)]["mode"] == "replace"
    assert _state.docs[chat_modes.DOCUMENT_KEY] == legacy
    writes_before = len(_state.writes)
    _install_timer(monkeypatch, "disabled", 0)
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "replace"
    _install_timer(monkeypatch, "active", 3600)
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "edit"
    assert len(_state.writes) == writes_before


@pytest.mark.asyncio
async def test_obsolete_and_invalid_modes_normalize_safely(_state):
    assert chat_modes.normalize_mode("hybrid") == ""
    assert chat_modes.normalize_mode("inherit") == ""
    assert chat_modes.normalize_mode("bogus") == ""
    assert chat_modes.normalize_mode("edit") == "edit"
    assert chat_modes.normalize_mode("replace") == "replace"
    assert chat_modes.is_obsolete_mode("hybrid") is True
    assert chat_modes.mode_for_timer("active") == "edit"
    assert chat_modes.mode_for_timer("disabled") == "replace"
    assert chat_modes.mode_for_timer("unknown") == "edit"
    assert chat_modes.mode_for_timer("anything-else") == "edit"


@pytest.mark.asyncio
async def test_unreadable_store_and_detection_failure_fail_safe(_state):
    _state.readable = False
    chat_modes.reset_for_tests()
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "edit"
    assert chat_modes.current()["default"] == "edit"


@pytest.mark.asyncio
async def test_any_active_duration_uses_edit_without_threshold(monkeypatch, _state):
    for period in (1, 5, 30, 60, 300, 3600, 86400, 604800, 315360000):
        _install_timer(monkeypatch, "active", period)
        info = await chat_modes.resolve_mode(CHAT)
        assert info["mode"] == "edit", period
        assert info["timer_state"] == "active"
        assert info["timer_period"] == period
    _install_timer(monkeypatch, "disabled", 0)
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "replace"
    _install_timer(monkeypatch, "unknown", None)
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "edit"


@pytest.mark.asyncio
async def test_snapshot_does_not_change_when_timer_changes_later(
    monkeypatch, _state,
):
    _install_timer(monkeypatch, "disabled", 0)
    snapshot = await chat_modes.resolve_mode(CHAT)
    assert snapshot["mode"] == "replace"
    _install_timer(monkeypatch, "active", 86400)
    assert snapshot["mode"] == "replace"
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "edit"


# ── replace safety and ordering ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_register_persists_before_inline_panel_and_original_delete(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    event = _Event(events=_state.events)

    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=event, client=client,
    )
    assert handle is not None
    events = _state.events
    handoff_write = events.index(f"write:{chat_interaction.DOCUMENT_KEY}")
    inline_send = events.index("inline_panel_send")
    delete_original = events.index("delete_original")
    assert inline_send < handoff_write < delete_original
    assert client.deleted == [(CHAT, [MSG])]
    assert handle.original_deleted is True
    assert helper.sent == [], "Replace must not use direct Helper channel sending"
    assert len(client.inline_sent) == 1
    panel = client.inline_sent[0]
    assert panel["chat_id"] == CHAT
    assert panel["query"] == f"ai_replace:{handle.request_id}"
    assert PROMPT.split("\n")[0] in panel["text"]
    record = await chat_interaction.get_request(handle.request_id)
    assert record["prompt"] == PROMPT
    assert record["message_id"] == MSG
    # The handoff is durable; the deletion flag is persisted by the next
    # required checkpoint instead of a separate running-state document write.
    assert record["status"] == "helper_sent"
    assert record["original_deleted"] is False
    assert record["helper_message_ids"] == [panel["id"]]


@pytest.mark.asyncio
async def test_replace_registration_failure_keeps_original_prompt(
    monkeypatch, _state,
):
    client = _SelfClient(_state.events)
    _state.write_ok = False
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is None
    # The handoff write failed, so the panel is removed and the original stays.
    assert len(client.inline_sent) == 1
    assert client.deleted == [(CHAT, [client.inline_sent[0]["id"]])]
    assert (CHAT, [MSG]) not in client.deleted
    assert chat_interaction.DOCUMENT_KEY not in _state.docs


@pytest.mark.asyncio
async def test_replace_handoff_persist_failure_keeps_original(
    monkeypatch, _state, caplog,
):
    client = _SelfClient(_state.events)

    # The handoff write fails; the next attempt may retain a compact failure.
    real_write = _state.write
    calls = {"count": 0}

    async def flaky_write(key, value):
        calls["count"] += 1
        if calls["count"] == 1:
            return False
        return await real_write(key, value)

    monkeypatch.setattr(db_client, "settings_document_write", flaky_write)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is None
    assert len(client.inline_sent) == 1
    assert client.deleted == [(CHAT, [client.inline_sent[0]["id"]])]
    assert (CHAT, [MSG]) not in client.deleted
    # Only the compact failure summary is retained for diagnosis.
    parsed = json.loads(_state.docs[chat_interaction.DOCUMENT_KEY])
    records = list(parsed["requests"].values())
    assert records[0]["prompt"] == PROMPT
    assert records[0]["status"] == "failed"
    assert records[0]["helper_message_ids"] == []


@pytest.mark.asyncio
async def test_replace_inline_failure_falls_back_to_edit_and_keeps_prompt(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)

    async def fail_trigger(*_args, **_kwargs):
        return False, CHAT, 0, ""

    monkeypatch.setattr(inline_engine, "trigger", fail_trigger)
    event, client, _engine, store = await _drive_execute(
        monkeypatch, EngineResult(success=True, response="Edit fallback answer"),
        mode="replace", helper=helper, client=client,
    )
    assert client.deleted == []
    assert event.deleted == 0
    assert client.inline_sent == []
    assert any("Edit fallback answer" in str(text) for text in event.edits)
    parsed = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])
    records = list(parsed["requests"].values())
    assert records and all(item["prompt"] == PROMPT for item in records)
    edit_records = [item for item in records if item.get("mode") == "edit"]
    assert edit_records and edit_records[-1]["status"] == "completed"


@pytest.mark.asyncio
async def test_replace_success_uses_inline_panel_and_native_buttons(monkeypatch, _state):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    result = _web_result("Final **answer** text")
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text="Final **answer** text",
        result=result, event=_Event(), client=client,
    )
    assert delivery.success is True
    assert helper.sent == [], "Replace must not use direct Helper channel sending"
    assert len(client.inline_sent) == 1
    panel = client.inline_sent[0]
    panel_id = panel["id"]
    assert panel_id != MSG
    assert delivery.message_ids == (panel_id,)
    assert handle.helper_message_id == panel_id
    assert client.edits == [], "the self client must not edit the inline message"
    assert client.sent == [], "Replace must not send a separate final message"
    final = helper.inline_edits[-1]
    assert final["message_id"] == panel_id
    assert final["inline_id"].id == panel_id
    assert "Final" in final["text"] and "answer" in final["text"]
    assert all(edit["message_id"] == panel_id for edit in helper.inline_edits)
    for edit in helper.inline_edits:
        _assert_compact_answer_keyboard(edit["buttons"], handle.request_id)
    assert client.deleted == [(CHAT, [MSG])]
    labels = _button_texts(panel["buttons"])
    assert any("Sources" in label for label in labels)
    assert any("Continue Search" in label for label in labels)
    assert any("Answer Is Wrong" in label for label in labels)
    datas = _button_data(panel["buttons"])
    assert f"action:ai_reply_sources:{handle.request_id}:0" in datas
    assert f"action:ai_reply_continue:{handle.request_id}" in datas
    assert f"action:ai_reply_wrong:{handle.request_id}" in datas
    record = await chat_interaction.get_request(handle.request_id)
    assert [s["url"] for s in record["sources"]] == [
        "https://example.com/a",
        "https://example.org/b",
        "https://fetched.example/final",
    ]
    assert record["status"] == "completed"
    assert record["prompt"] == PROMPT
    assert record["message_id"] == MSG
    assert record["helper_chat_id"] == CHAT
    assert record["helper_message_ids"] == [panel_id]
    assert record["final_message_id"] == panel_id
    assert record["inline_message_id"]
    inline_obj = inline_engine.unpack_inline_message_id(record["inline_message_id"])
    assert inline_engine.inline_message_message_id(inline_obj) == panel_id
    session = lifecycle_mod.get_lifecycle().sessions.get(CHAT, panel_id)
    assert session is not None


@pytest.mark.asyncio
async def test_replace_final_edit_failure_keeps_answer_without_new_message(
    monkeypatch, _state, caplog,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    panel_id = handle.helper_message_id

    helper.fail_inline_edit = True
    caplog.clear()
    caplog.set_level(logging.WARNING, logger="backend.ai.chat_interaction")
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text="Must not be lost",
        result=_web_result("Must not be lost"), event=_Event(), client=client,
    )
    assert delivery.success is False
    assert client.sent == [], "no separate final message on edit failure"
    assert helper.sent == []
    assert helper.edits == []
    assert client.edits == []
    record = await chat_interaction.get_request(handle.request_id)
    assert record["prompt"] == PROMPT
    assert record["status"] == "failed"
    assert record["helper_message_ids"] == [panel_id]
    assert "Must not be lost" in record["response_text"]
    assert "".join(record["rendered_chunks"]) == record["rendered_chunks"][0]
    assert "Must not be lost" in record["rendered_chunks"][0]
    log_text = "\n".join(item.getMessage() for item in caplog.records)
    assert f"request={handle.request_id} stage=final_panel_edit failed" in log_text


@pytest.mark.asyncio
async def test_replace_begin_via_execute_ai_happy_path(monkeypatch, _state):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    result = _web_result("Hello from replacement")
    event, client, _engine, store = await _drive_execute(
        monkeypatch, result, mode="replace", helper=helper, client=client,
    )
    assert client.deleted == [(CHAT, [MSG])]
    # Original message was never edited in Replace mode.
    assert event.edits == []
    assert event.replies == []
    assert helper.sent == []
    assert len(client.inline_sent) == 1
    panel = client.inline_sent[0]
    assert "Working" in panel["text"] or "┘─" in panel["text"]
    panel_id = panel["id"]
    assert panel_id != MSG
    assert client.edits == []
    final = helper.inline_edits[-1]
    assert final["message_id"] == panel_id
    assert "Hello from replacement" in final["text"]
    labels = _button_texts(panel["buttons"])
    assert any("Continue Search" in label for label in labels)
    assert any("Sources" in label for label in labels)
    assert any("Answer Is Wrong" in label for label in labels)
    parsed = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])
    record = list(parsed["requests"].values())[-1]
    assert record["status"] == "completed"
    assert record["prompt"] == PROMPT
    assert record["message_id"] == MSG
    assert record["helper_message_ids"] == [panel_id]
    assert record["final_message_id"] == panel_id


@pytest.mark.asyncio
async def test_replace_failure_path_edits_inline_panel_not_original(monkeypatch, _state):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    result = EngineResult(
        success=False, errors=["provider exploded"], response="",
        metadata={"tool_results": []},
    )
    # Engine failure path calls deliver_failure on the inline placeholder.
    event, client, _engine, _store = await _drive_execute(
        monkeypatch, result, mode="replace", helper=helper, client=client,
    )
    assert client.deleted == [(CHAT, [MSG])]
    assert event.edits == []
    assert client.inline_sent
    assert helper.inline_edits
    assert helper.inline_edits[-1]["message_id"] == client.inline_sent[0]["id"]
    assert "provider exploded" in helper.inline_edits[-1]["text"]
    assert client.edits == []


# ── hybrid and edit behavior ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_default_edit_edits_in_place_and_attaches_helper_companion(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    result = _web_result("Default normal answer")
    event, client, _engine, store = await _drive_execute(
        monkeypatch, result, mode="default-edit", helper=helper, client=client,
    )
    assert event.replies == []
    assert len(event.edits) >= 1
    final_edit = str(event.edits[-1])
    assert "Default normal answer" in final_edit
    assert "Sources" in final_edit
    assert "Source A" in final_edit
    entities = event.edit_calls[-1].get("formatting_entities") or []
    assert any(
        getattr(entity, "url", "") == "https://example.com/a"
        for entity in entities
    )
    assert event.edit_calls[-1].get("link_preview") is False
    assert client.deleted == []
    assert helper.sent, "Default/Edit controls need a Helper companion"
    companion = helper.sent[0]
    assert companion["chat_id"] == CHAT
    assert "Request" in companion["text"]
    labels = _button_texts(companion["buttons"])
    assert any("Sources" in label for label in labels)
    assert any("Continue Search" in label for label in labels)
    assert any("Answer Is Wrong" in label for label in labels)
    assert any("Chat mode" in label for label in labels)
    assert any("Dismiss" in label for label in labels)
    assert [len(row) for row in _button_rows(companion["buttons"])] == [3, 2]
    datas = _button_data(companion["buttons"])
    assert all("action:ai_reply_" in d for d in datas)
    parsed = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])
    record = list(parsed["requests"].values())[-1]
    assert record["mode"] == "edit"
    assert record["helper_message_ids"] == [companion["id"]]
    assert record["prompt"] == PROMPT
    assert record["answer_message_id"] == MSG
    assert record["capabilities"]["sources"] is True
    _sources_text, source_rows = chat_interaction.reply_sources_view(record, 0)
    assert "https://example.com/a" in _button_urls(source_rows)
    # ReplyResolver is registered with the edited in-place answer message.
    from backend.ai.context.reply_resolver import get_resolver
    resolved = get_resolver().resolve(MSG, chat_id=CHAT)
    assert resolved is not None


@pytest.mark.asyncio
async def test_edit_helper_unavailable_still_delivers_answer(monkeypatch, _state):
    client = _SelfClient(_state.events)
    result = EngineResult(success=True, response="No helper needed")
    event, client, _engine, _store = await _drive_execute(
        monkeypatch, result, mode="default-edit", helper=None, client=client,
    )
    assert len(event.edits) >= 1
    assert any("No helper needed" in str(text) for text in event.edits)
    assert event.replies == []
    assert client.deleted == []


@pytest.mark.asyncio
async def test_edit_mode_edits_in_place_and_filters_buttons_to_capabilities(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    result = EngineResult(success=True, response="Standard answer")
    event, client, _engine, _store = await _drive_execute(
        monkeypatch, result, mode="default-edit", helper=helper, client=client,
    )
    assert event.replies == []
    assert client.deleted == []
    assert any("Standard answer" in str(text) for text in event.edits)
    assert len(helper.sent) == 1
    rows = _button_rows(helper.sent[0]["buttons"])
    datas = _button_data(helper.sent[0]["buttons"])
    # No sources and no search tool: Sources and Continue Search are hidden.
    assert not any("ai_reply_sources" in d for d in datas)
    assert not any("ai_reply_continue" in d for d in datas)
    assert any("ai_reply_wrong" in d for d in datas)
    assert any("ai_reply_view" in d for d in datas)
    assert any("ai_reply_close" in d for d in datas)
    assert all(len(row) <= 3 for row in rows)


@pytest.mark.asyncio
async def test_snapshot_mode_is_used_even_if_timer_changes_during_request(
    monkeypatch, _state,
):
    import backend.bot.handlers.ai_unified as ai_unified

    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    event = _Event()
    _install_timer(monkeypatch, "disabled", 0)
    _install_helper(monkeypatch, helper)

    class _ChangingEngine(_Engine):
        async def execute(self, request, status_callback=None):
            _install_timer(monkeypatch, "active", 86400)
            return self._result

    monkeypatch.setattr(ai_unified, "_engine", _ChangingEngine(
        EngineResult(success=True, response="Snapshot answer")
    ))
    monkeypatch.setattr(ai_unified, "_restore_config", AsyncMock(return_value=None))
    monkeypatch.setattr(ai_unified, "_load_telegram_chat_context", AsyncMock(return_value=None))
    monkeypatch.setattr("backend.ai.config_store.record_request", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "backend.runtime.task_guard.guarded_create_task", lambda coro, **kw: coro.close(),
    )
    await ai_unified._execute_ai(
        event, owner_id=OWNER, prompt_text=PROMPT, trigger_word="Nova",
        tz_str="UTC", client=client,
    )
    # Request started with a disabled timer (Replace) and kept that snapshot
    # even though the chat timer became active during the request.
    assert client.deleted == [(CHAT, [MSG])]
    assert event.replies == []
    assert len(client.inline_sent) == 1
    assert helper.inline_edits
    assert helper.inline_edits[-1]["message_id"] == client.inline_sent[0]["id"]
    assert "Snapshot answer" in helper.inline_edits[-1]["text"]
    assert client.edits == []
    assert helper.sent == []
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "edit"


# ── callbacks, sources and panels ───────────────────────────────────────────


async def _completed_replace(monkeypatch, _state):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    result = _web_result("Callback answer")
    await handle.deliver_success(
        user_message=PROMPT, response_text="Callback answer",
        result=result, event=_Event(), client=client,
    )
    return handle, helper, client


@pytest.mark.asyncio
async def test_helper_callbacks_are_chat_bound_validated_and_idempotent(
    monkeypatch, _state,
):
    handle, helper, client = await _completed_replace(monkeypatch, _state)
    rid = handle.request_id
    helper_msg = handle.helper_message_id
    assert helper_msg == client.inline_sent[0]["id"] != MSG
    deleted_before_callbacks = list(client.deleted)
    assert deleted_before_callbacks == [(CHAT, [MSG])]
    callback_event = _Event(chat_id=CHAT, message_id=helper_msg)
    callback_event.message_id = helper_msg

    # Wrong chat cannot edit the helper message or change its mode view.
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "edit"
    assert (await chat_interaction.edit_reply_view(
        rid, OTHER_CHAT, helper_msg, "modes",
    )) is False
    assert callback_event.edits == []
    writes_before_views = len(_state.writes)

    # Mode view is automatic and read-only; it never writes mode overrides.
    await ai_chat_mode._ai_reply_view_action(callback_event, f"{rid}:modes", CHAT)
    assert "Chat interaction mode" in callback_event.edits[-1]
    assert "Auto-delete timer" in callback_event.edits[-1]
    assert "Effective: Default/Edit" in callback_event.edits[-1]
    modes_buttons = _button_data(callback_event.edit_calls[-1]["buttons"])
    assert not any("set_mode" in d for d in modes_buttons)
    assert any("ai_reply_view" in d for d in modes_buttons)
    assert len(_state.writes) == writes_before_views
    # The active response keeps its own mode snapshot.
    record = await chat_interaction.get_request(rid)
    assert record["mode"] == "replace"
    await ai_chat_mode._ai_reply_view_action(callback_event, f"{rid}:answer", CHAT)
    assert "Callback answer" in callback_event.edits[-1]

    # Sources subview uses stored real records and paginates.
    await ai_chat_mode._ai_reply_sources_action(callback_event, f"{rid}:0", CHAT)
    assert "Stored source records: 3" in callback_event.edits[-1]
    assert callback_event.edit_calls[-1]["buttons"] is not None

    # The user's original message id is rejected for every callback, even
    # though it is in the same chat and belongs to the same request record.
    wrong_event = _Event(chat_id=CHAT, message_id=MSG)
    wrong_event.message_id = MSG
    edits_before_wrong = len(callback_event.edits)
    assert await chat_interaction.continue_reply_search(rid, CHAT, MSG) is False
    assert await chat_interaction.mark_reply_wrong(rid, CHAT, MSG) is False
    assert await chat_interaction.edit_reply_view(rid, CHAT, MSG, "modes") is False
    assert (await chat_interaction.close_reply_request(rid, CHAT, MSG))[0] is False
    await ai_chat_mode._ai_reply_continue_action(wrong_event, f"{rid}:", CHAT)
    await ai_chat_mode._ai_reply_wrong_action(wrong_event, f"{rid}:", CHAT)
    assert len(callback_event.edits) == edits_before_wrong
    assert wrong_event.edits == []
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "edit"
    assert client.deleted == deleted_before_callbacks

    # Continue Search and Answer Is Wrong run the existing AI engine and edit
    # only the exact Helper message, preserving the compact 3+2 keyboard.
    engine = _FollowupEngine([
        _web_result("Expanded callback answer"),
        _web_result("Corrected callback answer"),
    ])
    _install_followup_engine(monkeypatch, engine)
    edits_before_followup = len(helper.inline_edits)
    await ai_chat_mode._ai_reply_continue_action(callback_event, rid, CHAT)
    await _wait_followups(rid)
    assert engine.calls == 1
    assert len(helper.inline_edits) > edits_before_followup
    final = helper.inline_edits[-1]
    assert final["message_id"] == helper_msg
    assert "Expanded callback answer" in final["text"]
    _assert_compact_answer_keyboard(final["buttons"], rid)

    await ai_chat_mode._ai_reply_wrong_action(callback_event, rid, CHAT)
    await _wait_followups(rid)
    assert engine.calls == 2
    final = helper.inline_edits[-1]
    assert final["message_id"] == helper_msg
    assert "Corrected callback answer" in final["text"]
    _assert_compact_answer_keyboard(final["buttons"], rid)
    assert helper.edits == []

    # Dismiss is chat-bound and idempotent. The Self-Bot deletes the inline
    # message it sent; the Helper Bot is not asked to delete in the chat.
    await ai_chat_mode._ai_reply_close_action(callback_event, rid, OTHER_CHAT)
    assert client.deleted == deleted_before_callbacks
    await ai_chat_mode._ai_reply_close_action(callback_event, rid, CHAT)
    assert client.deleted == deleted_before_callbacks + [(CHAT, [helper_msg])]
    assert helper.deleted == []
    assert lifecycle_mod.get_lifecycle().sessions.get(CHAT, helper_msg) is None
    await ai_chat_mode._ai_reply_close_action(callback_event, rid, CHAT)
    assert len(client.deleted) == len(deleted_before_callbacks) + 1
    assert (await chat_interaction.edit_reply_view(
        rid, CHAT, helper_msg, "answer",
    )) is False


@pytest.mark.asyncio
async def test_sources_survive_reload_and_keep_real_urls(monkeypatch, _state):
    handle, helper, client = await _completed_replace(monkeypatch, _state)
    rid = handle.request_id
    chat_interaction.reset_for_tests()
    loaded = await chat_interaction.get_request(rid)
    assert loaded is not None
    assert [s["url"] for s in loaded["sources"]] == [
        "https://example.com/a",
        "https://example.org/b",
        "https://fetched.example/final",
    ]
    text, rows = chat_interaction.reply_answer_text(loaded), chat_interaction.reply_answer_rows(loaded)
    assert "Callback answer" in text
    assert "Sources" not in text
    assert "https://example.com/a" not in text
    assert "https://example.org/b" not in text
    assert "https://fetched.example/final" not in text
    assert "more in Sources" not in text
    assert _button_urls(rows) == []
    assert [len(row) for row in _button_rows(rows)] == [3, 2]
    _sources_text, source_rows = chat_interaction.reply_sources_view(loaded, 0)
    assert _button_urls(source_rows) == [
        "https://example.com/a",
        "https://example.org/b",
        "https://fetched.example/final",
    ]
    # Reloaded inline Replace record edits through the Helper Bot's inline id.
    assert await chat_interaction.edit_reply_view(
        rid, CHAT, handle.helper_message_id, "answer",
    ) is True
    assert helper.inline_edits[-1]["message_id"] == handle.helper_message_id
    assert helper.edits == []
    assert client.edits == []


@pytest.mark.asyncio
async def test_record_owner_mismatch_is_rejected(monkeypatch, _state):
    handle, helper, _client = await _completed_replace(monkeypatch, _state)
    inline_engine.set_owner_id(OWNER + 1)
    try:
        assert await chat_interaction.edit_reply_view(
            handle.request_id, CHAT, handle.helper_message_id, "modes",
        ) is False
        ok, detail = await chat_interaction.close_reply_request(
            handle.request_id, CHAT, handle.helper_message_id,
        )
        assert ok is False and "does not belong" in detail
        assert helper.deleted == []
    finally:
        inline_engine.set_owner_id(OWNER)


@pytest.mark.asyncio
async def test_helper_views_paginate_sources_without_losing_records(_state):
    tool_results = [{
        "tool_name": "web_fetch",
        "success": True,
        "data": {"url": "https://site.example/0", "title": "Page 0"},
    }]
    results = [
        {"title": f"Result {i}", "url": f"https://result.example/{i}"}
        for i in range(12)
    ]
    tool_results.append({
        "tool_name": "web_search", "success": True, "data": {"results": results},
    })
    result = EngineResult(
        success=True, response="Many sources",
        metadata={"tool_results": tool_results},
    )
    sources = chat_interaction.extract_sources(result)
    assert len(sources) == 13
    record = {
        "id": "abcdef1234", "chat_id": CHAT, "mode": "replace",
        "prompt": "q", "sources": sources, "rendered_chunks": ["answer"],
        "response_text": "answer", "companion_text": "",
    }
    _text, rows = chat_interaction.reply_sources_view(record, 0)
    assert any("ai_reply_sources:abcdef1234:1" in d for d in _button_data(rows))
    text2, rows2 = chat_interaction.reply_sources_view(record, 1)
    assert "Stored source records: 13" in text2
    # Order follows the real result records: web_fetch first, then search results.
    assert _button_urls(rows2) == [f"https://result.example/{i}" for i in range(7, 12)]


@pytest.mark.asyncio
async def test_ai_settings_exposes_mode_control_and_current_chat_switch(
    monkeypatch, _state,
):
    from backend.bot.handlers import ai as ai_handler

    monkeypatch.setattr(
        ai_handler, "_get_saved_config", AsyncMock(return_value={}),
    )
    monkeypatch.setattr(ai_handler, "_get_owner_id", AsyncMock(return_value=OWNER))
    title, body, buttons = await ai_handler._ai_settings_panel_handler(None, "")
    assert "Interaction mode · automatic" in body
    assert "Hybrid" not in body
    assert "action:ai_chat_modes_current" in _button_data(buttons)

    event = _Event(chat_id=CHAT)
    title, body, buttons = await ai_chat_mode._ai_chat_modes_current_action(
        event, "", CHAT,
    )
    assert f"`{CHAT}`" in body
    assert "Auto-delete timer: Unknown" in body
    assert "Effective: Default/Edit" in body
    assert "Hybrid" not in body
    datas = _button_data(buttons)
    assert "panel:ai_settings" in datas
    assert not any("ai_chat_set_mode" in d for d in datas)
    assert not any("ai_chat_set_default" in d for d in datas)


@pytest.mark.asyncio
async def test_overview_shows_automatic_rules_and_read_only_chat_view(
    monkeypatch, _state,
):
    title, body, buttons = await ai_chat_mode._ai_chat_modes_panel_handler(None, "")
    assert "Automatic selection" in body
    assert "Active auto-delete timer → Default/Edit" in body
    assert "Disabled auto-delete timer → Replace" in body
    assert "Unknown timer state → Default/Edit" in body
    assert "Hybrid" not in body
    datas = _button_data(buttons)
    assert not any("ai_chat_set_mode" in d for d in datas)
    assert not any("ai_chat_set_default" in d for d in datas)
    assert not any("panel:ai_chat_mode:" in d for d in datas)

    _install_timer(monkeypatch, "active", 7 * 24 * 60 * 60)
    title, body, buttons = await ai_chat_mode._ai_chat_modes_panel_handler(
        _Event(chat_id=CHAT), "",
    )
    assert f"Current chat: `{CHAT}`" in body
    assert "Auto-delete timer · Active (604800s)" in body
    assert "Effective · Default/Edit" in body
    assert "action:ai_chat_modes_current" in _button_data(buttons)

    _install_timer(monkeypatch, "disabled", 0)
    _title, body, _buttons = await ai_chat_mode._ai_chat_modes_current_action(
        _Event(chat_id=CHAT), "", CHAT,
    )
    assert "Auto-delete timer: Disabled" in body
    assert "Effective: Replace / Helper Panel" in body
    assert _state.writes == [], "viewing automatic mode must never write settings"

    _install_timer(monkeypatch, "unknown", None)
    _title, body, _buttons = await ai_chat_mode._ai_chat_modes_current_action(
        _Event(chat_id=CHAT), "", CHAT,
    )
    assert "Auto-delete timer: Unknown" in body
    assert "Effective: Default/Edit" in body


def test_registration_uses_existing_panel_and_action_registries(monkeypatch):
    registered = {"panels": [], "actions": [], "builders": []}
    monkeypatch.setattr(
        ai_chat_mode, "register_panel",
        lambda name, handler, **kw: registered["panels"].append((name, kw)),
    )
    monkeypatch.setattr(
        ai_chat_mode, "register_action",
        lambda name, handler: registered["actions"].append(name),
    )
    monkeypatch.setattr(
        ai_chat_mode, "register_inline_builder",
        lambda name, builder: registered["builders"].append(name),
    )
    ai_chat_mode.register(None, OWNER)
    assert {name for name, _kw in registered["panels"]} == {"ai_chat_modes"}
    assert set(registered["builders"]) == {"ai_chat_modes", "ai_replace"}
    assert set(registered["actions"]) == {
        "ai_chat_modes_current",
        "ai_reply_view", "ai_reply_sources",
        "ai_reply_close", "ai_reply_continue", "ai_reply_wrong",
    }


@pytest.mark.asyncio
async def test_render_answer_chunks_and_preserve_request_delivery():
    from backend.ai.tools import delivery

    chunks = delivery.render_answer_chunks("Q", "A" * 100, False)
    assert len(chunks) == 1 and "A" * 100 in chunks[0]

    replies = []

    async def reply(text):
        replies.append(text)
        return SimpleNamespace(id=1234)

    async def edit(_text):  # pragma: no cover - must not edit original
        raise AssertionError("preserve_request must reply, not edit")

    event = SimpleNamespace(reply=reply, edit=edit)
    result = await delivery.deliver_response(
        event, "Q", "Answer", False, preserve_request=True,
    )
    assert result.success and result.message_ids == (1234,)
    assert replies and "Answer" in replies[0]


@pytest.mark.asyncio
async def test_content_language_persists_reloads_and_write_failure_is_visible(
    monkeypatch, _state,
):
    from backend.ai import language as language_ai
    from backend.ai.database.manager import get_repository_manager
    from backend.bot.handlers import ai as ai_handler

    monkeypatch.setattr(ai_handler, "_get_saved_config", AsyncMock(return_value={}))
    monkeypatch.setattr(ai_handler, "_get_owner_id", AsyncMock(return_value=OWNER))
    repo = get_repository_manager().preferences
    repo.update(OWNER, {"language": "English"})

    snapshot = await content_language.ensure_loaded(OWNER)
    assert snapshot["readable"] is True
    assert snapshot["language"] == ""
    ok, detail = await content_language.set_language("fa", OWNER)
    assert ok is True and detail == "Saved."
    assert content_language.DOCUMENT_KEY in _state.docs
    stored = json.loads(_state.docs[content_language.DOCUMENT_KEY])
    assert stored["language"] == "fa"
    assert language_ai.global_preference(OWNER) == "fa"

    # Simulate a restart: the in-memory preferences snapshot starts at default,
    # then startup restore reloads the document into it.
    repo.update(OWNER, {"language": "English"})
    content_language.reset_for_tests()
    loaded = await content_language.load(OWNER)
    assert loaded["readable"] is True and loaded["language"] == "fa"
    assert language_ai.global_preference(OWNER) == "fa"

    _title, body, buttons = await ai_handler._ai_settings_panel_handler(None, "")
    assert "Persian" in body
    assert "bot_settings" in body
    assert "action:ai_content_language" in _button_data(buttons)

    # The settings action persists the next language and mirrors it for AI tasks.
    _title, body, _buttons = await ai_handler._ai_content_language_action(_Event(), "", CHAT)
    assert "Arabic" in body
    assert json.loads(_state.docs[content_language.DOCUMENT_KEY])["language"] == "ar"
    assert language_ai.global_preference(OWNER) == "ar"

    # A failed write is refused and stays visible; no memory-only fallback.
    _state.write_ok = False
    writes_before = len(_state.writes)
    _title, body, _buttons = await ai_handler._ai_content_language_action(_Event(), "", CHAT)
    assert "refused the write" in body and "nothing changed" in body
    assert len(_state.writes) == writes_before
    assert json.loads(_state.docs[content_language.DOCUMENT_KEY])["language"] == "ar"
    assert language_ai.global_preference(OWNER) == "ar"

    # An unreadable document is shown as unavailable and cannot be overwritten.
    _state.readable = False
    content_language.reset_for_tests()
    _title, body, _buttons = await ai_handler._ai_settings_panel_handler(None, "")
    assert "Unavailable" in body and "could not be read" in body
    ok, detail = await content_language.set_language("fa", OWNER)
    assert ok is False and "could not be read" in detail
    assert language_ai.global_preference(OWNER) == "ar"


@pytest.mark.asyncio
async def test_startup_restores_interaction_mode_and_content_language(
    monkeypatch, _state,
):
    from backend.ai import language as language_ai
    from backend.ai.database.manager import get_repository_manager
    from backend.runtime.supervisor import RuntimeSupervisor

    legacy = json.dumps({
        "schema_version": 1,
        "default": "hybrid",
        "chats": {str(CHAT): {"mode": "hybrid", "title": "Old"}},
    })
    _state.docs[chat_modes.DOCUMENT_KEY] = legacy
    assert (await content_language.set_language("fa", OWNER))[0] is True

    chat_modes.reset_for_tests()
    content_language.reset_for_tests()
    get_repository_manager().preferences.update(OWNER, {"language": "English"})
    supervisor = RuntimeSupervisor.__new__(RuntimeSupervisor)
    supervisor.owner_id = OWNER
    await supervisor._restore_ai_chat_modes()
    await supervisor._restore_ai_content_language()
    assert chat_modes.is_loaded() is True
    assert chat_modes.current()["default"] == "edit"
    assert _state.docs[chat_modes.DOCUMENT_KEY] == legacy
    _install_timer(monkeypatch, "disabled", 0)
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "replace"
    _install_timer(monkeypatch, "active", 3600)
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "edit"
    assert content_language.is_loaded() is True
    assert content_language.current_code() == "fa"
    assert language_ai.global_preference(OWNER) == "fa"


@pytest.mark.asyncio
async def test_configured_supabase_unavailable_fails_closed_without_memory_fallback(
    monkeypatch, _state,
):
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "service-role-key")
    monkeypatch.setattr(db_client, "get_db", lambda: None)

    async def real_state(key):
        return await db_client._run_sync(db_client._bot_settings_get_state_sync, key)

    async def real_write(key, value):
        return await db_client._run_sync(
            db_client._bot_settings_put_sync, key, value,
        )

    monkeypatch.setattr(db_client, "settings_document_state", real_state)
    monkeypatch.setattr(db_client, "settings_document_write", real_write)
    before_docs = dict(db_client._fallback.get("bot_settings") or {})
    state = await db_client.settings_document_state("probe-document")
    assert state == (None, False)
    assert await db_client.settings_document_write("probe-document", "{}") is False
    assert dict(db_client._fallback.get("bot_settings") or {}) == before_docs

    # Both persistence surfaces refuse writes and report unreadability.
    content_language.reset_for_tests()
    snapshot = await content_language.ensure_loaded(OWNER)
    assert snapshot["readable"] is False
    ok, detail = await content_language.set_language("fa", OWNER)
    assert ok is False and "could not be read" in detail
    chat_modes.reset_for_tests()
    loaded = await chat_modes.load()
    assert loaded["default"] == "edit" and loaded["chats"] == {}
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "edit"


@pytest.mark.asyncio
async def test_live_supergroup_replace_uses_inline_panel_end_to_end(
    monkeypatch, _state, caplog,
):
    live_chat = -1003519098524
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    caplog.set_level(logging.INFO, logger="backend.ai.chat_interaction")
    event = _Event(chat_id=live_chat, message_id=MSG)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=live_chat, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=event, client=client,
    )
    assert handle is not None
    assert helper.sent == [], "Replace must use the inline menu flow"
    assert len(client.inline_sent) == 1
    panel = client.inline_sent[0]
    placeholder_id = panel["id"]
    assert placeholder_id != MSG
    assert panel["chat_id"] == live_chat
    assert client.deleted == [(live_chat, [MSG])]
    record = await chat_interaction.get_request(handle.request_id)
    assert record["message_id"] == MSG
    assert record["helper_chat_id"] == live_chat
    assert record["helper_message_ids"] == [placeholder_id]
    log_text = "\n".join(item.getMessage() for item in caplog.records)
    assert (
        f"[AI_INTERACTION] request={handle.request_id} stage=inline_panel "
        f"sent chat={live_chat} msg={placeholder_id}"
        in log_text
    )
    assert (
        f"[AI_INTERACTION] request={handle.request_id} stage=helper_handoff ok "
        f"chat={live_chat} helper_msg={placeholder_id}"
        in log_text
    )
    assert f"user_msg={MSG}" in log_text
    session = lifecycle_mod.get_lifecycle().sessions.get(live_chat, placeholder_id)
    assert session is not None
    assert lifecycle_mod.get_lifecycle().sessions.get(live_chat, MSG) is None

    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text="Live supergroup answer",
        result=_web_result("Live supergroup answer"), event=event, client=client,
    )
    assert delivery.success is True
    assert len(client.inline_sent) == 1
    final = helper.inline_edits[-1]
    assert final["message_id"] == placeholder_id
    assert final["inline_id"].id == placeholder_id
    assert "Live supergroup answer" in final["text"]
    assert client.edits == []
    assert client.sent == []
    labels = _button_texts(panel["buttons"])
    assert any("Sources" in label for label in labels)
    assert any("Continue Search" in label for label in labels)
    assert any("Answer Is Wrong" in label for label in labels)
    assert helper.deleted == []
    assert all(edit["message_id"] == placeholder_id for edit in helper.inline_edits)

    callback = _Event(chat_id=live_chat, message_id=placeholder_id)
    callback.message_id = placeholder_id
    engine = _FollowupEngine([
        _web_result("Live continued answer"),
        _web_result("Live corrected answer"),
    ])
    _install_followup_engine(monkeypatch, engine)
    await ai_chat_mode._ai_reply_continue_action(
        callback, handle.request_id, live_chat,
    )
    await _wait_followups(handle.request_id)
    assert "Live continued answer" in helper.inline_edits[-1]["text"]
    _assert_compact_answer_keyboard(
        helper.inline_edits[-1]["buttons"], handle.request_id,
    )
    await ai_chat_mode._ai_reply_wrong_action(
        callback, handle.request_id, live_chat,
    )
    await _wait_followups(handle.request_id)
    assert "Live corrected answer" in helper.inline_edits[-1]["text"]
    _assert_compact_answer_keyboard(
        helper.inline_edits[-1]["buttons"], handle.request_id,
    )

    edits_before = len(callback.edits)
    assert await chat_interaction.continue_reply_search(
        handle.request_id, OTHER_CHAT, placeholder_id,
    ) is False
    assert await chat_interaction.continue_reply_search(
        handle.request_id, live_chat, MSG,
    ) is False
    assert len(callback.edits) == edits_before
    record = await chat_interaction.get_request(handle.request_id)
    assert record["message_id"] == MSG
    assert record["final_message_id"] == placeholder_id
    assert record["helper_message_ids"] == [placeholder_id]
    assert record["original_deleted"] is True


@pytest.mark.asyncio
async def test_inline_failure_logs_safe_request_stage_type_and_trace(
    monkeypatch, _state, caplog,
):
    secret = "SESSION_STRING_SECRET_VALUE_NEVER_LOG"
    client = _SelfClient(_state.events)

    async def fail_trigger(*_args, **_kwargs):
        raise ValueError(f"{secret} {PROMPT} inline query failed")

    monkeypatch.setattr(inline_engine, "trigger", fail_trigger)
    caplog.set_level(logging.WARNING, logger="backend.ai.chat_interaction")

    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is None
    assert client.inline_sent == []
    assert client.deleted == []
    parsed = json.loads(_state.docs[chat_interaction.DOCUMENT_KEY])
    record = list(parsed["requests"].values())[0]
    rid = record["id"]
    log_text = "\n".join(item.getMessage() for item in caplog.records)
    assert (
        f"[AI_INTERACTION] request={rid} stage=inline_panel "
        "failed exc=ValueError trace=" in log_text
    )
    assert "chat_interaction.py:" in log_text
    assert "fail_trigger" in log_text
    assert secret not in log_text
    assert PROMPT.split("\n")[0] not in log_text
    assert "inline query failed" not in log_text


@pytest.mark.asyncio
async def test_final_panel_edit_failure_logs_stage_type_and_trace(
    monkeypatch, _state, caplog,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    placeholder_id = handle.helper_message_id
    secret = "FINAL_EDIT_SECRET_NEVER_LOG"

    helper.inline_edit_exception = ValueError(f"{secret} {PROMPT}")
    caplog.clear()
    caplog.set_level(logging.WARNING, logger="backend.ai.chat_interaction")

    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text="Top up answer",
        result=_web_result("Top up answer"), event=_Event(), client=client,
    )
    assert delivery.success is False
    log_text = "\n".join(item.getMessage() for item in caplog.records)
    assert (
        f"[AI_INTERACTION] request={handle.request_id} stage=final_panel_edit "
        "failed exc=ValueError trace=" in log_text
    )
    assert secret not in log_text
    assert PROMPT.split("\n")[0] not in log_text
    assert len(client.inline_sent) == 1
    assert helper.sent == []
    assert client.sent == []
    assert client.edits == []
    record = await chat_interaction.get_request(handle.request_id)
    assert record["status"] == "failed"
    assert record["helper_message_ids"] == [placeholder_id]
    assert "Top up answer" in record["response_text"]


@pytest.mark.asyncio
async def test_final_panel_edit_rpc_error_logs_code_and_recovery_callback_preserves_answer(
    monkeypatch, _state, caplog,
):
    from telethon.errors.rpcerrorlist import InlineBotRequiredError

    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    placeholder_id = handle.helper_message_id
    helper.inline_edit_exception = InlineBotRequiredError(request=None)
    caplog.clear()
    caplog.set_level(logging.WARNING, logger="backend.ai.chat_interaction")

    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text="Recovered answer",
        result=_web_result("Recovered answer"), event=_Event(), client=client,
    )
    assert delivery.success is False
    log_text = "\n".join(item.getMessage() for item in caplog.records)
    assert (
        f"[AI_INTERACTION] request={handle.request_id} stage=final_panel_edit "
        "failed exc=InlineBotRequiredError trace=" in log_text
    )
    assert "rpc_code=403" in log_text
    assert "rpc_error=FORBIDDEN" in log_text
    assert client.sent == [], "edit failure must not send a separate final message"
    assert helper.sent == []
    record = await chat_interaction.get_request(handle.request_id)
    assert record["status"] == "failed"
    assert record["helper_message_ids"] == [placeholder_id]
    assert record["final_message_id"] == 0
    assert "Recovered answer" in record["response_text"]
    assert "Recovered answer" in record["rendered_chunks"][0]
    # The stored answer is still reachable through a Helper inline callback on
    # the exact Working message; that path uses the callback's inline id.
    callback = _Event(
        chat_id=CHAT, message_id=placeholder_id,
        inline_id=_inline_id_for(placeholder_id),
    )
    callback.message_id = placeholder_id
    await ai_chat_mode._ai_reply_view_action(
        callback, f"{handle.request_id}:answer", CHAT,
    )
    assert "Recovered answer" in callback.edits[-1]
    assert record["helper_message_ids"] == [placeholder_id]


@pytest.mark.asyncio
async def test_peer_resolution_failure_logs_stage_without_message_content(
    monkeypatch, _state, caplog,
):
    helper = _HelperClient(_state.events)
    _install_helper(monkeypatch, helper)
    secret = "PEER_RESOLVE_SECRET_NEVER_LOG"
    body_marker = "MESSAGE_CONTENT_MARKER_NEVER_LOG"

    def fail_peer(_chat_id):
        raise ValueError(f"{secret} {body_marker}")

    monkeypatch.setattr(chat_interaction, "_helper_peer", fail_peer)
    caplog.set_level(logging.WARNING, logger="backend.ai.chat_interaction")
    sent = await chat_interaction._send_helper_message(
        CHAT, body_marker, None,
        request_id="abcdef1234", stage="hybrid_companion_send",
    )
    assert sent is None
    log_text = "\n".join(item.getMessage() for item in caplog.records)
    assert (
        "[AI_INTERACTION] request=abcdef1234 stage=helper_peer_resolve "
        "failed exc=ValueError trace=" in log_text
    )
    assert "chat_interaction.py:" in log_text
    assert "fail_peer" in log_text
    assert secret not in log_text
    assert body_marker not in log_text


@pytest.mark.asyncio
async def test_self_client_is_never_used_to_edit_replace_inline_message(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    self_edit_calls: list = []

    async def spy_edit(*args, **kwargs):
        self_edit_calls.append((args, kwargs))
        raise AssertionError("self client must not edit a via-bot inline message")

    monkeypatch.setattr(client, "edit_message", spy_edit)
    helper.fail_inline_edit = True
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text="No self edit",
        result=_web_result("No self edit"), event=_Event(), client=client,
    )
    assert delivery.success is False
    assert self_edit_calls == []
    assert client.sent == []
    assert len(client.inline_sent) == 1
    assert client.deleted == [(CHAT, [MSG])]
    record = await chat_interaction.get_request(handle.request_id)
    assert record["status"] == "failed"
    assert record["response_text"] and "No self edit" in record["response_text"]


@pytest.mark.asyncio
async def test_inline_handoff_binds_session_and_edits_only_inline_message(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    inline_id = client.inline_sent[0]["id"]
    assert inline_id != MSG
    assert handle.message_id == MSG
    assert handle.helper_message_id == inline_id
    record = await chat_interaction.get_request(handle.request_id)
    assert record["message_id"] == MSG
    assert record["helper_chat_id"] == CHAT
    assert record["helper_message_ids"] == [inline_id]
    # Session binding belongs to the new inline message, never the user message.
    sessions = lifecycle_mod.get_lifecycle().sessions
    assert sessions.get(CHAT, inline_id) is not None
    assert sessions.get(CHAT, MSG) is None
    # Deleting the original command used the Self client only.
    assert client.deleted == [(CHAT, [MSG])]
    assert helper.deleted == []
    assert helper.edits == []

    await handle.deliver_success(
        user_message=PROMPT, response_text="Owned answer",
        result=_web_result("Owned answer"), event=_Event(), client=client,
    )
    assert helper.sent == []
    assert client.edits == []
    assert helper.inline_edits
    assert all(edit["message_id"] == inline_id for edit in helper.inline_edits)
    assert all(edit["message_id"] != MSG for edit in helper.inline_edits)
    assert helper.deleted == []


@pytest.mark.asyncio
async def test_inline_message_id_equal_to_user_message_id_is_rejected(
    monkeypatch, _state, caplog,
):
    client = _SelfClient(_state.events)

    async def reused_trigger(self_client, chat_id, query):
        self_client.events.append("inline_send_reused_user_id")
        return True, chat_id, MSG, ""

    monkeypatch.setattr(inline_engine, "trigger", reused_trigger)
    caplog.set_level(logging.WARNING, logger="backend.ai.chat_interaction")
    event, client, _engine, store = await _drive_execute(
        monkeypatch, EngineResult(success=True, response="Edit fallback answer"),
        mode="replace", client=client,
    )
    # An inline result that reuses the user's message id is refused; the flow
    # falls back to normal Edit mode and never edits or deletes via inline.
    assert client.deleted == []
    assert event.deleted == 0
    assert client.edits == []
    assert any("Edit fallback answer" in str(text) for text in event.edits)
    log_text = "\n".join(item.getMessage() for item in caplog.records)
    assert "stage=inline_panel failed exc=ReusedUserMessageId" in log_text
    parsed = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])
    records = list(parsed["requests"].values())
    assert records and records[0]["prompt"] == PROMPT
    assert records[0]["status"] == "failed"
    assert records[0]["helper_message_ids"] == []


@pytest.mark.asyncio
async def test_replace_renders_exact_rtl_connector_layout_and_buttons(
    monkeypatch, _state,
):
    from backend.ai.context.provenance import strip_ai_provenance_marker

    question = "سؤال من"
    answer = "پاسخ من"
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=question, display_prompt=question, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    panel = client.inline_sent[0]
    assert panel["text"].startswith("\u200c\u200f│ ")
    assert panel["text"].count("\u200c\u200f│\u2069") == 1
    delivery = await handle.deliver_success(
        user_message=question, response_text=answer,
        result=_web_result(answer), event=_Event(), client=client,
    )
    assert delivery.success is True
    final_text = helper.inline_edits[-1]["text"]
    visible = strip_ai_provenance_marker(final_text)
    assert visible.startswith(
        "\u200c\u200f│ سؤال من\u2069\n"
        "\u200c\u200f│\u2069\n"
        "\u200c\u200f┘─ پاسخ من\u2069"
    )
    assert "Sources" not in visible
    assert "https://example.com/a" not in visible
    assert "https://fetched.example/final" not in visible
    assert "more in Sources" not in visible
    assert helper.inline_edits[-1]["link_preview"] is False
    labels = _button_texts(panel["buttons"])
    assert any("Sources" in label for label in labels)
    assert any("Continue Search" in label for label in labels)
    assert any("Answer Is Wrong" in label for label in labels)
    datas = _button_data(panel["buttons"])
    assert f"action:ai_reply_sources:{handle.request_id}:0" in datas
    assert f"action:ai_reply_continue:{handle.request_id}" in datas
    assert f"action:ai_reply_wrong:{handle.request_id}" in datas


@pytest.mark.asyncio
async def test_replace_multiline_persian_answer_keeps_lines_lists_and_rtl_marks(
    monkeypatch, _state,
):
    from backend.ai.context.provenance import strip_ai_provenance_marker
    from backend.helper import symbols as sym

    question = "سؤال چندخطی\nخط دوم"
    answer = "پاراگراف اول\n\n- مورد یک\n- مورد دو\nخط آخر"
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=question, display_prompt=question, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    delivery = await handle.deliver_success(
        user_message=question, response_text=answer,
        result=_web_result(answer), event=_Event(), client=client,
    )
    assert delivery.success is True
    visible = strip_ai_provenance_marker(helper.inline_edits[-1]["text"])
    lines = visible.split("\n")
    assert lines[0] == "\u200c\u200f│ سؤال چندخطی\u2069"
    assert lines[1] == "\u200c\u200f│ خط دوم\u2069"
    assert lines[2] == "\u200c\u200f│\u2069"
    assert lines[3] == "\u200c\u200f┘─ پاراگراف اول\u2069"
    assert lines[4] == "    \u200c\u200f\u2069"
    assert lines[5] == f"    \u200c\u200f{sym.BULLET} مورد یک\u2069"
    assert lines[6] == f"    \u200c\u200f{sym.BULLET} مورد دو\u2069"
    assert lines[7] == "    \u200c\u200fخط آخر\u2069"
    assert "┘─" in visible and "─┘" not in visible
    assert "└─" not in visible
    assert "Sources" not in visible
    assert "https://example.com/a" not in visible


@pytest.mark.asyncio
async def test_replace_keyboard_rows_are_compact_and_horizontal(monkeypatch, _state):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    panel = client.inline_sent[0]
    rows = _button_rows(panel["buttons"])
    assert [len(row) for row in rows] == [3, 2]
    assert all(len(row) >= 2 for row in rows)
    assert "Sources" in rows[0][0]
    assert "Continue Search" in rows[0][1]
    assert "Answer Is Wrong" in rows[0][2]
    assert "Chat mode" in rows[1][0]
    assert "Dismiss" in rows[1][1]
    datas = _button_data(panel["buttons"])
    assert datas == [
        f"action:ai_reply_sources:{handle.request_id}:0",
        f"action:ai_reply_continue:{handle.request_id}",
        f"action:ai_reply_wrong:{handle.request_id}",
        f"action:ai_reply_view:{handle.request_id}:modes",
        f"action:ai_reply_close:{handle.request_id}",
    ]


@pytest.mark.asyncio
async def test_replace_edits_working_inline_message_in_place_only(monkeypatch, _state):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    event, client, _engine, store = await _drive_execute(
        monkeypatch, _web_result("In-place final answer"),
        mode="replace", helper=helper, client=client,
    )
    assert len(client.inline_sent) == 1
    panel_id = client.inline_sent[0]["id"]
    assert panel_id != MSG
    assert client.sent == [], "Replace must not send a separate final message"
    assert helper.sent == [], "Replace must not send a Helper channel message"
    assert event.edits == [] and event.replies == []
    assert client.edits == [], "the self client must not perform the edit"
    parsed = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])
    record = list(parsed["requests"].values())[-1]
    rid = record["id"]
    assert helper.inline_edits, "final answer must edit the Working message"
    assert len(helper.inline_edits) >= 2, "status edit plus final edit"
    for edit in helper.inline_edits:
        assert edit["message_id"] == panel_id
        _assert_compact_answer_keyboard(edit["buttons"], rid)
    assert "In-place final answer" in helper.inline_edits[-1]["text"]
    assert record["status"] == "completed"
    assert record["final_message_id"] == panel_id
    assert record["answer_message_id"] == panel_id
    assert len(record["rendered_chunks"]) == 1


@pytest.mark.asyncio
async def test_consecutive_tool_progress_edits_and_final_keep_keyboard_and_callbacks(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    panel_id = client.inline_sent[0]["id"]
    rid = handle.request_id

    # Consecutive tool-progress edits must each carry the full 3+2 keyboard.
    for label in (
        "Searching the web...",
        "Reading search results...",
        "Summarizing the answer...",
    ):
        await handle.status(label)
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text="Final answer after tools",
        result=_web_result("Final answer after tools"),
        event=_Event(), client=client,
    )
    assert delivery.success is True
    assert delivery.message_ids == (panel_id,)
    assert len(helper.inline_edits) == 4
    for edit in helper.inline_edits:
        assert edit["message_id"] == panel_id
        assert edit["inline_id"].id == panel_id
        _assert_compact_answer_keyboard(edit["buttons"], rid)
    assert "Final answer after tools" in helper.inline_edits[-1]["text"]
    assert "Sources" not in helper.inline_edits[-1]["text"]
    assert "https://example.com/a" not in helper.inline_edits[-1]["text"]
    assert "https://fetched.example/final" not in helper.inline_edits[-1]["text"]
    assert all(edit["link_preview"] is False for edit in helper.inline_edits)
    assert client.edits == [] and client.sent == [] and helper.sent == []

    # The keyboard on the same message stays functional after every edit.
    callback = _Event(
        chat_id=CHAT, message_id=panel_id,
        inline_id=_inline_id_for(panel_id),
    )
    callback.message_id = panel_id
    engine = _FollowupEngine([
        _web_result("Tool follow-up answer"),
        _web_result("Tool corrected answer"),
    ])
    _install_followup_engine(monkeypatch, engine)
    edits_before_continue = len(helper.inline_edits)
    await ai_chat_mode._ai_reply_continue_action(callback, rid, CHAT)
    await _wait_followups(rid)
    assert len(helper.inline_edits) > edits_before_continue
    _assert_compact_answer_keyboard(helper.inline_edits[-1]["buttons"], rid)
    assert "Tool follow-up answer" in helper.inline_edits[-1]["text"]

    await ai_chat_mode._ai_reply_wrong_action(callback, rid, CHAT)
    await _wait_followups(rid)
    _assert_compact_answer_keyboard(helper.inline_edits[-1]["buttons"], rid)
    assert "Tool corrected answer" in helper.inline_edits[-1]["text"]

    await ai_chat_mode._ai_reply_view_action(callback, f"{rid}:answer", CHAT)
    _assert_compact_answer_keyboard(callback.edit_calls[-1]["buttons"], rid)

    await ai_chat_mode._ai_reply_sources_action(callback, f"{rid}:0", CHAT)
    assert "Stored source records: 3" in callback.edits[-1]
    assert callback.edit_calls[-1]["buttons"] is not None
    assert "https://example.com/a" in _button_urls(
        callback.edit_calls[-1]["buttons"]
    )

    await ai_chat_mode._ai_reply_view_action(callback, f"{rid}:modes", CHAT)
    assert callback.edit_calls[-1]["buttons"] is not None
    mode_datas = _button_data(callback.edit_calls[-1]["buttons"])
    assert not any("set_mode" in d for d in mode_datas)
    assert f"action:ai_reply_close:{rid}" not in mode_datas
    assert f"action:ai_reply_view:{rid}:answer" in mode_datas
    assert "Chat interaction mode" in callback.edits[-1]

    # Dismiss still deletes the same message instead of editing it.
    edits_before_close = len(callback.edit_calls)
    await ai_chat_mode._ai_reply_close_action(callback, f"{rid}:", CHAT)
    assert client.deleted[-1] == (CHAT, [panel_id])
    assert helper.deleted == []
    assert len(callback.edit_calls) == edits_before_close
    record = await chat_interaction.get_request(rid)
    assert record["closed"] is True
    assert await chat_interaction.edit_reply_view(
        rid, CHAT, panel_id, "answer",
    ) is False


@pytest.mark.asyncio
async def test_execute_with_many_tool_progress_edits_and_summary_keeps_keyboard(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    long_answer = "Main answer.\n\n" + "\n".join(
        f"- important finding {i}: " + ("detail " * 25) for i in range(120)
    )
    result = _web_result(long_answer)

    class _ProgressEngine(_Engine):
        async def execute(self, request, status_callback=None):
            for label in (
                "Searching the web...",
                "Reading search results...",
                "Reading page 2...",
                "Summarizing the answer...",
            ):
                if status_callback is not None:
                    await status_callback(label)
            return self._result

    event, client, _engine, store = await _drive_execute(
        monkeypatch, result, mode="replace", helper=helper, client=client,
        engine=_ProgressEngine(result),
    )
    assert len(client.inline_sent) == 1
    panel_id = client.inline_sent[0]["id"]
    parsed = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])
    record = list(parsed["requests"].values())[-1]
    rid = record["id"]
    assert len(helper.inline_edits) == 5, "4 progress edits plus final delivery"
    for label, edit in zip(
        (
            "Searching the web...",
            "Reading search results...",
            "Reading page 2...",
            "Summarizing the answer...",
        ),
        helper.inline_edits[:-1],
    ):
        assert label in edit["text"]
        assert edit["message_id"] == panel_id
        assert edit["inline_id"].id == panel_id
        _assert_compact_answer_keyboard(edit["buttons"], rid)
    final = helper.inline_edits[-1]
    assert final["message_id"] == panel_id
    assert final["inline_id"].id == panel_id
    assert "Main answer" in final["text"]
    assert "Sources" not in final["text"]
    assert "https://example.com/a" not in final["text"]
    assert "https://fetched.example/final" not in final["text"]
    assert "more in Sources" not in final["text"]
    assert final["link_preview"] is False
    assert len(final["text"].encode("utf-16-le")) // 2 <= chat_interaction.SINGLE_MESSAGE_LIMIT
    _assert_compact_answer_keyboard(final["buttons"], rid)
    assert event.edits == [] and event.replies == []
    assert client.edits == [] and client.sent == [] and helper.sent == []
    assert record["status"] == "completed"
    assert record["final_message_id"] == panel_id


@pytest.mark.asyncio
async def test_long_response_is_summarized_into_same_message(monkeypatch, _state):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)

    class _ProviderManager:
        def __init__(self):
            self.calls: list = []

        async def chat(self, messages):
            self.calls.append(messages)
            return SimpleNamespace(
                success=True,
                text="Short summary: main answer and key findings.",
            )

    class _SummaryEngine:
        def __init__(self):
            self.provider_manager = _ProviderManager()

    engine = _SummaryEngine()
    long_answer = "Main answer.\n\n" + "\n".join(
        f"- important finding {i}: " + ("detail " * 25) for i in range(120)
    )
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    panel_id = client.inline_sent[0]["id"]
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text=long_answer,
        result=_web_result(long_answer), event=_Event(), client=client,
        engine=engine,
    )
    assert delivery.success is True
    assert delivery.message_ids == (panel_id,)
    assert len(engine.provider_manager.calls) == 1
    assert len(client.inline_sent) == 1
    assert client.edits == []
    assert len(helper.inline_edits) == 1
    assert helper.inline_edits[0]["message_id"] == panel_id
    assert client.sent == []
    text = helper.inline_edits[0]["text"]
    assert len(text.encode("utf-16-le")) // 2 <= chat_interaction.SINGLE_MESSAGE_LIMIT
    assert "Short summary: main answer and key findings." in text
    assert "Sources" not in text
    assert "https://example.com/a" not in text
    assert "https://fetched.example/final" not in text
    record = await chat_interaction.get_request(handle.request_id)
    assert record["status"] == "completed"
    assert len(record["rendered_chunks"]) == 1
    assert record["answer_message_id"] == panel_id


@pytest.mark.asyncio
async def test_long_response_deterministic_fallback_keeps_findings_and_sources(
    monkeypatch, _state,
):
    from backend.ai.context.provenance import strip_ai_provenance_marker

    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    long_answer = "Main answer first sentence.\n" + "\n".join(
        f"- finding {i}: " + ("detail " * 30) for i in range(120)
    )
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    panel_id = client.inline_sent[0]["id"]
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text=long_answer,
        result=_web_result(long_answer), event=_Event(), client=client,
    )
    assert delivery.success is True
    assert delivery.message_ids == (panel_id,)
    assert len(client.inline_sent) == 1
    assert client.edits == []
    assert len(helper.inline_edits) == 1
    assert helper.inline_edits[0]["message_id"] == panel_id
    assert client.sent == [], "No chunk/extra message may be sent"
    text = helper.inline_edits[0]["text"]
    assert len(text.encode("utf-16-le")) // 2 <= chat_interaction.SINGLE_MESSAGE_LIMIT
    visible = strip_ai_provenance_marker(text)
    assert "Main answer first sentence." in visible
    assert "finding 0" in visible
    assert "…" in visible
    assert "Sources" not in visible
    assert "https://example.com/a" not in visible
    assert "more in Sources" not in visible
    assert "└─" in visible, "Replace exact directional connector layout retained"
    record = await chat_interaction.get_request(handle.request_id)
    assert record["status"] == "completed"
    assert len(record["rendered_chunks"]) == 1
    assert record["answer_message_id"] == panel_id


# ── inline edit identity (updateBotInlineSend / editInlineBotMessage) ────────


def test_inline_message_id_pack_roundtrip_and_message_id():
    from backend.helper.inline_engine import (
        inline_message_message_id, pack_inline_message_id,
        unpack_inline_message_id,
    )

    modern = tl_types.InputBotInlineMessageID64(
        dc_id=2, owner_id=-1001234567890, id=4242, access_hash=123456789,
    )
    legacy = tl_types.InputBotInlineMessageID(
        dc_id=2, id=4242, access_hash=987654321,
    )
    for obj in (modern, legacy):
        packed = pack_inline_message_id(obj)
        assert packed and len(packed) <= 128
        restored = unpack_inline_message_id(packed)
        assert type(restored) is type(obj)
        for field in ("dc_id", "id", "access_hash"):
            assert getattr(restored, field) == getattr(obj, field)
        if isinstance(obj, tl_types.InputBotInlineMessageID64):
            assert restored.owner_id == obj.owner_id
        assert inline_message_message_id(obj) == 4242

    assert pack_inline_message_id(object()) == ""
    assert unpack_inline_message_id("") is None
    assert unpack_inline_message_id("not-a-valid-id") is None
    assert inline_message_message_id(object()) == 0


@pytest.mark.asyncio
async def test_update_bot_inline_send_requires_exact_owner_query_and_keyboard_id():
    query = "ai_replace:abcdef1234"
    waiter = inline_engine.expect_inline_send(query, OWNER)
    try:
        good = _inline_id_for(55)
        # Wrong user, wrong query and no inline id (result without keyboard)
        # must not resolve or associate the waiter.
        assert inline_engine.handle_bot_inline_send(
            tl_types.UpdateBotInlineSend(
                user_id=OWNER + 1, query=query, id="0", msg_id=good,
            ),
            owner_id=OWNER,
        ) is False
        assert inline_engine.handle_bot_inline_send(
            tl_types.UpdateBotInlineSend(
                user_id=OWNER, query="ai_replace:other12345", id="0",
                msg_id=good,
            ),
            owner_id=OWNER,
        ) is False
        assert inline_engine.handle_bot_inline_send(
            tl_types.UpdateBotInlineSend(
                user_id=OWNER, query=query, id="0", msg_id=None,
            ),
            owner_id=OWNER,
        ) is False
        assert waiter.done() is False
        assert inline_engine.handle_bot_inline_send(
            tl_types.UpdateBotInlineSend(
                user_id=OWNER, query=query, id="0", msg_id=good,
            ),
            owner_id=OWNER,
        ) is True
        assert waiter.done() is True
        assert await waiter is good
        # A duplicate delivery does not resolve twice or overwrite.
        assert inline_engine.handle_bot_inline_send(
            tl_types.UpdateBotInlineSend(
                user_id=OWNER, query=query, id="0", msg_id=good,
            ),
            owner_id=OWNER,
        ) is False
    finally:
        inline_engine.discard_inline_send_waiter(query, OWNER, waiter)


@pytest.mark.asyncio
async def test_registered_helper_raw_handler_resolves_inline_send_waiter():
    from telethon import events as tl_events

    class _RecordingHelper:
        def __init__(self):
            self.builders: list = []
            self.handlers: list = []

        def on(self, builder):
            def decorator(handler):
                self.builders.append(builder)
                self.handlers.append(handler)
                return handler
            return decorator

    helper = _RecordingHelper()
    inline_engine.register_inline_handler(helper, OWNER)
    assert helper.handlers[-1].__name__ == "_inline_router"
    raw_index = next(
        index for index, builder in enumerate(helper.builders)
        if isinstance(builder, tl_events.Raw)
    )
    query = "ai_replace:0123456789"
    waiter = inline_engine.expect_inline_send(query, OWNER)
    inline_obj = _inline_id_for(77)
    try:
        await helper.handlers[raw_index](
            tl_types.UpdateBotInlineSend(
                user_id=OWNER, query=query, id="0", msg_id=inline_obj,
            )
        )
        assert await waiter is inline_obj
    finally:
        inline_engine.discard_inline_send_waiter(query, OWNER, waiter)


@pytest.mark.asyncio
async def test_replace_missing_inline_identity_removes_working_and_falls_back_to_edit(
    monkeypatch, _state, caplog,
):
    helper = _HelperClient(_state.events)
    _install_helper(monkeypatch, helper)
    _install_inline_trigger(monkeypatch, deliver=False)
    monkeypatch.setattr(chat_interaction, "INLINE_ID_WAIT_S", 0.02)
    caplog.set_level(logging.WARNING, logger="backend.ai.chat_interaction")

    event, client, _engine, store = await _drive_execute(
        monkeypatch, EngineResult(success=True, response="Edit after missing id"),
        mode="replace", helper=helper,
    )
    working_id = client.inline_sent[0]["id"]
    # The uneditable inline Working message is removed again; the original is
    # kept and Edit mode delivers the answer in place.
    assert client.deleted == [(CHAT, [working_id])]
    assert event.deleted == 0
    assert event.replies == []
    assert any("Edit after missing id" in str(text) for text in event.edits)
    assert client.edits == [] and helper.inline_edits == [] and client.sent == []
    log_text = "\n".join(item.getMessage() for item in caplog.records)
    assert "stage=inline_identity failed exc=InlineIdMissing" in log_text
    assert "hint=enable_inline_feedback" in log_text
    parsed = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])
    records = list(parsed["requests"].values())
    record = next(item for item in records if item.get("mode") == "replace")
    assert record["status"] == "failed"
    assert record["prompt"] == PROMPT
    assert record["inline_message_id"] == ""
    assert record["helper_message_ids"] == []
    edit_record = next(item for item in records if item.get("mode") == "edit")
    assert edit_record["status"] == "completed"
    assert edit_record["answer_message_id"] == MSG
    assert len(helper.sent) == 1


@pytest.mark.asyncio
async def test_replace_inline_identity_mismatch_is_rejected_and_falls_back_to_edit(
    monkeypatch, _state, caplog,
):
    helper = _HelperClient(_state.events)
    _install_helper(monkeypatch, helper)
    _install_inline_trigger(
        monkeypatch, inline_id_factory=lambda msg_id: _inline_id_for(msg_id + 100),
    )
    monkeypatch.setattr(chat_interaction, "INLINE_ID_WAIT_S", 0.02)
    caplog.set_level(logging.WARNING, logger="backend.ai.chat_interaction")

    event, client, _engine, store = await _drive_execute(
        monkeypatch, EngineResult(success=True, response="Edit after mismatch"),
        mode="replace", helper=helper,
    )
    working_id = client.inline_sent[0]["id"]
    assert client.deleted == [(CHAT, [working_id])]
    assert event.deleted == 0
    assert any("Edit after mismatch" in str(text) for text in event.edits)
    assert client.edits == [] and helper.inline_edits == [] and client.sent == []
    log_text = "\n".join(item.getMessage() for item in caplog.records)
    assert "stage=inline_identity failed exc=InlineMessageIdMismatch" in log_text
    assert f"msg={working_id}" in log_text
    assert f"inline_msg={working_id + 100}" in log_text
    parsed = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])
    records = list(parsed["requests"].values())
    replace_records = [item for item in records if item.get("mode") == "replace"]
    assert replace_records
    record = replace_records[-1]
    assert record["status"] == "failed"
    assert record["inline_message_id"] == ""
    assert any(
        item.get("mode") == "edit" and item.get("status") == "completed"
        for item in records
    )


@pytest.mark.asyncio
async def test_captured_inline_identity_is_bound_to_request_chat_owner_and_message(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    panel_id = client.inline_sent[0]["id"]
    record = await chat_interaction.get_request(handle.request_id)
    assert record["owner_id"] == OWNER
    assert record["chat_id"] == CHAT
    assert record["message_id"] == MSG
    assert record["helper_message_ids"] == [panel_id]
    stored = inline_engine.unpack_inline_message_id(record["inline_message_id"])
    assert isinstance(stored, tl_types.InputBotInlineMessageID64)
    assert stored.dc_id == 2 and stored.access_hash == 987654321
    assert inline_engine.inline_message_message_id(stored) == panel_id
    assert handle.inline_edit_id is not None
    assert inline_engine.inline_message_message_id(handle.inline_edit_id) == panel_id
    # The exact inline id captured by Telegram is what the Helper Bot edits.
    await handle.deliver_success(
        user_message=PROMPT, response_text="Bound answer",
        result=_web_result("Bound answer"), event=_Event(), client=client,
    )
    edit = helper.inline_edits[-1]
    assert edit["inline_id"].id == panel_id
    assert edit["inline_id"].access_hash == 987654321
    assert edit["inline_id"].dc_id == 2
    _assert_compact_answer_keyboard(edit["buttons"], handle.request_id)
    assert client.edits == [] and client.sent == []


@pytest.mark.asyncio
async def test_legacy_inline_message_id_is_accepted_for_helper_edit(monkeypatch, _state):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    _install_inline_trigger(
        monkeypatch,
        inline_id_factory=lambda msg_id: tl_types.InputBotInlineMessageID(
            dc_id=2, id=msg_id, access_hash=777,
        ),
    )
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    panel_id = client.inline_sent[0]["id"]
    record = await chat_interaction.get_request(handle.request_id)
    stored = inline_engine.unpack_inline_message_id(record["inline_message_id"])
    assert isinstance(stored, tl_types.InputBotInlineMessageID)
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text="Legacy id answer",
        result=_web_result("Legacy id answer"), event=_Event(), client=client,
    )
    assert delivery.success is True
    assert helper.inline_edits[-1]["message_id"] == panel_id
    assert isinstance(helper.inline_edits[-1]["inline_id"], tl_types.InputBotInlineMessageID)
    assert client.edits == [] and client.sent == []


@pytest.mark.asyncio
async def test_callback_carries_and_persists_exact_inline_identity(monkeypatch, _state, caplog):
    handle, helper, client = await _completed_replace(monkeypatch, _state)
    rid = handle.request_id
    helper_msg = handle.helper_message_id
    assert await chat_interaction.update_request(rid, inline_message_id="") is True
    assert (await chat_interaction.get_request(rid))["inline_message_id"] == ""
    caplog.set_level(logging.WARNING, logger="backend.ai.chat_interaction")

    # A callback whose inline id names another message is never persisted.
    wrong_event = _Event(
        chat_id=CHAT, message_id=helper_msg,
        inline_id=_inline_id_for(helper_msg + 1),
    )
    wrong_event.message_id = helper_msg
    engine = _FollowupEngine([
        _web_result("Recovered through callback"),
        _web_result("Recovered through exact callback"),
    ])
    _install_followup_engine(monkeypatch, engine)
    assert await chat_interaction.continue_reply_search(
        rid, CHAT, helper_msg, event=wrong_event, engine=engine,
    ) is True
    assert "Recovered through callback" in wrong_event.edits[-1]
    assert (await chat_interaction.get_request(rid))["inline_message_id"] == ""
    assert "stage=callback_inline_id failed exc=InlineMessageIdMismatch" in "\n".join(
        item.getMessage() for item in caplog.records
    )

    # The callback for the exact message provides the inline identity when the
    # update did not reach the bot, and the record persists it.
    good_event = _Event(
        chat_id=CHAT, message_id=helper_msg,
        inline_id=_inline_id_for(helper_msg),
    )
    good_event.message_id = helper_msg
    assert await chat_interaction.continue_reply_search(
        rid, CHAT, helper_msg, event=good_event, engine=engine,
    ) is True
    record = await chat_interaction.get_request(rid)
    stored = inline_engine.unpack_inline_message_id(record["inline_message_id"])
    assert stored is not None
    assert inline_engine.inline_message_message_id(stored) == helper_msg
    assert "Recovered through exact callback" in helper.inline_edits[-1]["text"]
    assert helper.edits == [] and client.edits == []


@pytest.mark.asyncio
async def test_inline_edit_returning_false_logs_refusal_and_keeps_answer(
    monkeypatch, _state, caplog,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None

    async def refuse(*_args, **_kwargs):
        return False

    monkeypatch.setattr(helper, "edit_message", refuse)
    caplog.set_level(logging.WARNING, logger="backend.ai.chat_interaction")
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text="Refused edit answer",
        result=_web_result("Refused edit answer"), event=_Event(), client=client,
    )
    assert delivery.success is False
    log_text = "\n".join(item.getMessage() for item in caplog.records)
    assert "stage=final_panel_edit failed exc=InlineEditRefused" in log_text
    record = await chat_interaction.get_request(handle.request_id)
    assert record["status"] == "failed"
    assert "Refused edit answer" in record["response_text"]
    assert client.sent == [] and client.edits == []


# ── Continue Search / Answer Is Wrong actual-payload regressions ─────────────


def _payload_from_final_panel(helper, prefix: str) -> str:
    payloads = _button_data(helper.inline_edits[-1]["buttons"])
    matches = [data for data in payloads if data.startswith(prefix)]
    assert matches, f"missing payload {prefix!r} in {payloads!r}"
    return matches[0]


@pytest.mark.asyncio
async def test_continue_search_actual_callback_payload_runs_ai_and_edits_same_message(
    monkeypatch, _state,
):
    handle, helper, client = await _completed_replace(monkeypatch, _state)
    rid = handle.request_id
    panel_id = handle.helper_message_id
    payload = _payload_from_final_panel(helper, "action:ai_reply_continue:")
    assert payload == f"action:ai_reply_continue:{rid}"
    order: list[str] = []
    engine = _FollowupEngine(
        [
            _web_result(
                "Expanded research answer",
                sources=[{"title": "New Source", "url": "https://new.example/x"}],
            )
        ],
        order=order,
    )
    _install_followup_engine(monkeypatch, engine)
    edits_before = len(helper.inline_edits)

    event = await _click_callback_payload(payload, panel_id, order=order)
    await _wait_followups(rid)

    assert event.answered == 1
    assert order[0] == "answer"
    assert "engine" in order and order.index("answer") < order.index("engine")
    assert engine.calls == 1
    request = engine.requests[0]
    assert request.session_id == f"owner-{OWNER}-chat-{CHAT}"
    assert request.metadata == {
        "interaction_followup": "continue_search",
        "interaction_request_id": rid,
    }
    assert "Continue the research" in request.user_message
    assert PROMPT.split("\n")[0] in request.user_message
    assert "Callback answer" in request.user_message
    assert "https://example.com/a" in request.user_message
    assert "https://fetched.example/final" in request.user_message

    new_edits = helper.inline_edits[edits_before:]
    assert len(new_edits) >= 2
    for edit in new_edits:
        assert edit["message_id"] == panel_id
        assert edit["inline_id"].id == panel_id
        _assert_compact_answer_keyboard(edit["buttons"], rid)
    assert any("Searching" in edit["text"] for edit in new_edits)
    final = new_edits[-1]
    assert "Expanded research answer" in final["text"]
    assert "Sources" not in final["text"]
    assert "https://example.com/a" not in final["text"]
    assert "https://new.example/x" not in final["text"]
    assert "more in Sources" not in final["text"]
    assert all(edit["link_preview"] is False for edit in new_edits)
    assert client.sent == [] and helper.sent == [] and client.edits == []
    assert len(client.inline_sent) == 1

    record = await chat_interaction.get_request(rid)
    assert record["response_text"] == "Expanded research answer"
    assert record["status"] == "completed"
    assert [source["url"] for source in record["sources"]] == [
        "https://example.com/a",
        "https://example.org/b",
        "https://fetched.example/final",
        "https://new.example/x",
    ]
    _sources_text, source_rows = chat_interaction.reply_sources_view(record, 0)
    assert _button_urls(source_rows) == [
        "https://example.com/a",
        "https://example.org/b",
        "https://fetched.example/final",
        "https://new.example/x",
    ]


@pytest.mark.asyncio
async def test_answer_is_wrong_actual_callback_payload_runs_correction_and_edits_same_message(
    monkeypatch, _state,
):
    handle, helper, client = await _completed_replace(monkeypatch, _state)
    rid = handle.request_id
    panel_id = handle.helper_message_id
    payload = _payload_from_final_panel(helper, "action:ai_reply_wrong:")
    assert payload == f"action:ai_reply_wrong:{rid}"
    order: list[str] = []
    engine = _FollowupEngine(
        [_web_result("Corrected final answer")], order=order,
    )
    _install_followup_engine(monkeypatch, engine)
    edits_before = len(helper.inline_edits)

    event = await _click_callback_payload(payload, panel_id, order=order)
    await _wait_followups(rid)

    assert event.answered == 1
    assert order[0] == "answer"
    assert "engine" in order and order.index("answer") < order.index("engine")
    assert engine.calls == 1
    request = engine.requests[0]
    assert request.metadata["interaction_followup"] == "answer_is_wrong"
    assert "marked the previous answer as WRONG" in request.user_message
    assert PROMPT.split("\n")[0] in request.user_message
    assert "Callback answer" in request.user_message
    assert "https://example.com/a" in request.user_message

    new_edits = helper.inline_edits[edits_before:]
    assert len(new_edits) >= 2
    for edit in new_edits:
        assert edit["message_id"] == panel_id
        assert edit["inline_id"].id == panel_id
        _assert_compact_answer_keyboard(edit["buttons"], rid)
    final = new_edits[-1]
    assert "Corrected final answer" in final["text"]
    assert "Sources" not in final["text"]
    assert "https://example.com/a" not in final["text"]
    assert "https://fetched.example/final" not in final["text"]
    assert all(edit["link_preview"] is False for edit in new_edits)
    assert client.sent == [] and helper.sent == [] and client.edits == []
    assert len(client.inline_sent) == 1

    record = await chat_interaction.get_request(rid)
    assert record["response_text"] == "Corrected final answer"
    assert record["status"] == "completed"
    assert record["sources"][0]["url"] == "https://example.com/a"


@pytest.mark.asyncio
async def test_followup_duplicate_click_is_ignored_while_ai_request_is_running(
    monkeypatch, _state, caplog,
):
    handle, helper, client = await _completed_replace(monkeypatch, _state)
    rid = handle.request_id
    panel_id = handle.helper_message_id
    payload = _payload_from_final_panel(helper, "action:ai_reply_continue:")
    hold = asyncio.Event()
    engine = _FollowupEngine(
        [_web_result("Single duplicate-safe answer")], hold=hold,
    )
    _install_followup_engine(monkeypatch, engine)
    caplog.set_level(logging.INFO, logger="backend.ai.chat_interaction")
    edits_before = len(helper.inline_edits)

    first = await _click_callback_payload(payload, panel_id)
    await asyncio.wait_for(engine.started.wait(), timeout=2.0)
    assert first.answered == 1
    assert rid in chat_interaction._followups_inflight
    second = await _click_callback_payload(payload, panel_id)
    await asyncio.sleep(0)
    assert second.answered == 1
    assert engine.calls == 1
    log_text = "\n".join(item.getMessage() for item in caplog.records)
    assert f"request={rid} stage=followup_duplicate" in log_text
    assert "ignored=inflight" in log_text

    hold.set()
    await _wait_followups(rid)
    assert engine.calls == 1
    final = helper.inline_edits[-1]
    assert final["message_id"] == panel_id
    assert "Single duplicate-safe answer" in final["text"]
    _assert_compact_answer_keyboard(final["buttons"], rid)
    assert len(helper.inline_edits) > edits_before
    assert len(client.inline_sent) == 1


@pytest.mark.asyncio
async def test_expired_closed_request_shows_notice_and_keeps_keyboard_without_ai(
    monkeypatch, _state, caplog,
):
    handle, helper, client = await _completed_replace(monkeypatch, _state)
    rid = handle.request_id
    panel_id = handle.helper_message_id
    payload = _payload_from_final_panel(helper, "action:ai_reply_wrong:")
    assert await chat_interaction.update_request(rid, closed=True, status="closed")
    engine = _FollowupEngine([_web_result("Must not run")])
    _install_followup_engine(monkeypatch, engine)
    caplog.set_level(logging.WARNING, logger="backend.ai.chat_interaction")
    edits_before = len(helper.inline_edits)

    event = await _click_callback_payload(payload, panel_id)
    await _wait_followups(rid)

    assert event.answered == 1
    assert engine.calls == 0
    assert len(helper.inline_edits) == edits_before + 1
    edit = helper.inline_edits[-1]
    assert edit["message_id"] == panel_id
    assert "no longer available" in edit["text"]
    _assert_compact_answer_keyboard(edit["buttons"], rid)
    log_text = "\n".join(item.getMessage() for item in caplog.records)
    assert f"request={rid} stage=followup_expired action=answer_is_wrong reason=closed" in log_text


@pytest.mark.asyncio
async def test_expired_missing_request_shows_notice_and_keeps_keyboard_without_ai(
    monkeypatch, _state, caplog,
):
    handle, helper, client = await _completed_replace(monkeypatch, _state)
    rid = handle.request_id
    panel_id = handle.helper_message_id
    payload = _payload_from_final_panel(helper, "action:ai_reply_continue:")
    _state.docs[chat_interaction.DOCUMENT_KEY] = json.dumps(
        {"schema_version": 1, "requests": {}},
    )
    chat_interaction.reset_for_tests()
    engine = _FollowupEngine([_web_result("Must not run")])
    _install_followup_engine(monkeypatch, engine)
    caplog.set_level(logging.WARNING, logger="backend.ai.chat_interaction")
    edits_before = len(helper.inline_edits)

    event = await _click_callback_payload(payload, panel_id)
    await _wait_followups(rid)

    assert event.answered == 1
    assert engine.calls == 0
    assert helper.inline_edits == helper.inline_edits[:edits_before]
    assert event.edits and "no longer available" in event.edits[-1]
    assert event.edit_calls[-1]["buttons"] is not None
    # A missing request has no verifiable ownership or stored data, so no
    # callback button that cannot act meaningfully is shown.
    assert _button_data(event.edit_calls[-1]["buttons"]) == []
    log_text = "\n".join(item.getMessage() for item in caplog.records)
    assert f"request={rid} stage=followup_expired action=continue_search reason=not_found" in log_text


@pytest.mark.asyncio
async def test_followup_engine_failure_restores_previous_answer_and_logs_safe_stage(
    monkeypatch, _state, caplog,
):
    handle, helper, client = await _completed_replace(monkeypatch, _state)
    rid = handle.request_id
    panel_id = handle.helper_message_id
    payload = _payload_from_final_panel(helper, "action:ai_reply_continue:")
    secret = "FOLLOWUP_SECRET_NEVER_LOG"

    class _FailingEngine(_FollowupEngine):
        async def execute(self, request, status_callback=None):
            self.calls += 1
            self.requests.append(request)
            self.started.set()
            if status_callback is not None:
                await status_callback("Searching the web...")
            raise RuntimeError(f"{secret} {PROMPT}")

    engine = _FailingEngine()
    _install_followup_engine(monkeypatch, engine)
    caplog.set_level(logging.WARNING, logger="backend.ai.chat_interaction")
    edits_before = len(helper.inline_edits)

    event = await _click_callback_payload(payload, panel_id)
    await _wait_followups(rid)

    assert event.answered == 1
    assert engine.calls == 1
    new_edits = helper.inline_edits[edits_before:]
    assert len(new_edits) >= 2
    for edit in new_edits:
        assert edit["message_id"] == panel_id
        _assert_compact_answer_keyboard(edit["buttons"], rid)
    final = new_edits[-1]
    assert "Callback answer" in final["text"]
    assert "Search continuation failed" in final["text"]
    log_text = "\n".join(item.getMessage() for item in caplog.records)
    assert f"request={rid} stage=followup_continue_search failed exc=RuntimeError" in log_text
    assert secret not in log_text
    assert PROMPT.split("\n")[0] not in log_text
    record = await chat_interaction.get_request(rid)
    assert "Callback answer" in record["response_text"]
    assert record["status"] == "completed"
    assert len(client.inline_sent) == 1


# ── source presentation by interaction mode ─────────────────────────────────


def _decode_utf16_slice(text: str, offset: int, length: int) -> str:
    raw = text.encode("utf-16-le")
    return raw[offset * 2:(offset + length) * 2].decode("utf-16-le")


@pytest.mark.asyncio
async def test_default_edit_renders_compact_text_link_sources_with_persian_offsets(
    monkeypatch, _state,
):
    result = EngineResult(
        success=True,
        provider="dummy",
        model="dummy",
        response="پاسخ فارسی با یک یافته مهم.",
        metadata={
            "tool_results": [{
                "tool_name": "web_search",
                "success": True,
                "data": {
                    "results": [
                        {
                            "title": "منبع اول",
                            "url": "https://example.com/very/long/path/first",
                        },
                        {
                            "title": "منبع دوم",
                            "url": "https://example.org/second",
                        },
                        {
                            "title": "https://raw-title.example/very/long/title",
                            "url": "https://raw-title.example/page",
                        },
                    ],
                },
            }],
        },
    )
    event, _client, _engine, _store = await _drive_execute(
        monkeypatch, result, mode="default-edit", prompt="سؤال فارسی",
    )
    final_call = event.edit_calls[-1]
    text = final_call["text"]
    labels = ["منبع اول", "منبع دوم", "raw-title.example"]
    urls = [
        "https://example.com/very/long/path/first",
        "https://example.org/second",
        "https://raw-title.example/page",
    ]
    assert "پاسخ فارسی" in text
    assert "Sources" in text
    assert "more in Sources" not in text
    for label in labels:
        assert label in text
    for url in urls:
        assert url not in text
    assert final_call["link_preview"] is False
    entities = final_call.get("formatting_entities") or []
    assert len(entities) == len(urls)
    for entity, label, url in zip(entities, labels, urls):
        assert isinstance(entity, tl_types.MessageEntityTextUrl)
        assert entity.url == url
        assert _decode_utf16_slice(text, entity.offset, entity.length) == label


@pytest.mark.asyncio
async def test_edit_source_link_offsets_survive_rtl_layout_and_emoji():
    from backend.ai.tools import delivery

    calls: list[dict] = []

    async def edit(text, **kwargs):
        calls.append({"kind": "edit", "text": text, **kwargs})
        return SimpleNamespace(id=MSG)

    async def reply(text, **kwargs):
        calls.append({"kind": "reply", "text": text, **kwargs})
        return SimpleNamespace(id=MSG + len(calls))

    event = SimpleNamespace(edit=edit, reply=reply)
    sources = [
        {"title": "خبر فارسی 😀", "url": "https://news.example/very/long/path"},
        {"title": "", "url": "https://www.domain.example/page"},
    ]
    answer = "پاسخ فارسی با جزئیات 😀 و ادامه."
    question = "سؤال فارسی\nخط دوم"
    result = await delivery.deliver_response(
        event, question, answer, True, sources=sources,
    )
    assert result.success is True
    assert len(calls) == 1
    call = calls[0]
    text = call["text"]
    assert call["kind"] == "edit"
    assert call["link_preview"] is False
    assert "https://news.example/very/long/path" not in text
    assert "https://www.domain.example/page" not in text
    labels = ["خبر فارسی 😀", "domain.example"]
    entities = call.get("formatting_entities") or []
    assert len(entities) == 2
    for entity, label, url in zip(
        entities, labels, [s["url"] for s in sources],
    ):
        assert isinstance(entity, tl_types.MessageEntityTextUrl)
        assert entity.url == url
        assert _decode_utf16_slice(text, entity.offset, entity.length) == label
    assert "پاسخ فارسی" in text
    assert "سؤال فارسی" in text
    assert "Sources" in text
    assert "more in Sources" not in text


@pytest.mark.asyncio
async def test_edit_long_answer_preserves_chunks_and_keeps_sources_visible():
    from backend.ai.tools import delivery

    calls: list[dict] = []

    async def edit(text, **kwargs):
        calls.append({"kind": "edit", "text": text, **kwargs})
        return SimpleNamespace(id=MSG)

    async def reply(text, **kwargs):
        calls.append({"kind": "reply", "text": text, **kwargs})
        return SimpleNamespace(id=MSG + len(calls))

    event = SimpleNamespace(edit=edit, reply=reply)
    long_answer = "Main answer first line.\n" + "\n".join(
        f"- finding {i}: " + ("detail " * 30) for i in range(120)
    )
    sources = [
        {"title": "Long Source", "url": "https://long.example/path"},
        {"title": "Second", "url": "https://second.example/page"},
    ]
    result = await delivery.deliver_response(
        event, "Question", long_answer, False, sources=sources,
    )
    assert result.success is True
    texts = [call["text"] for call in calls]
    assert len(texts) == result.total_chunks >= 2
    assert "Main answer first line." in texts[0]
    assert "finding 0" in "\n".join(texts)
    assert "finding 119" in "\n".join(texts)
    for call in calls:
        assert len(call["text"].encode("utf-16-le")) // 2 <= delivery.SAFE_LIMIT
        assert call["link_preview"] is False
        assert "https://long.example/path" not in call["text"]
        assert "https://second.example/page" not in call["text"]
    final = calls[-1]
    assert "Sources" in final["text"]
    assert "Long Source" in final["text"]
    assert "Second" in final["text"]
    entities = final.get("formatting_entities") or []
    assert len(entities) == 2
    for entity, source in zip(entities, sources):
        assert isinstance(entity, tl_types.MessageEntityTextUrl)
        assert entity.url == source["url"]
        assert _decode_utf16_slice(
            final["text"], entity.offset, entity.length,
        ) == source["title"]


@pytest.mark.asyncio
async def test_strip_source_sections_keeps_answer_urls_and_inline_citations():
    from backend.ai.tools.delivery import strip_source_sections

    persian = (
        "پاسخ اصلی با استناد به https://inline.example/ref و منبع [1].\n\n"
        "منابع برای جزئیات بیشتر:\n"
        "- خبرگزاری نمونه — https://model.example/a\n"
        "- وب‌سایت دوم — https://model.example/b"
    )
    assert strip_source_sections(persian) == (
        "پاسخ اصلی با استناد به https://inline.example/ref و منبع [1]."
    )
    english = (
        "Answer body.\n\n**Sources:**\n"
        "1. First — https://model.example/a\n"
        "2. Second — https://model.example/b"
    )
    assert strip_source_sections(english) == "Answer body."
    inline = (
        "The answer cites https://inline.example/ref directly.\n"
        "Sources are explained inside this sentence."
    )
    assert strip_source_sections(inline) == inline
    # A heading inside the answer is not a trailing source list.
    middle = "Sources\nThis is discussed first.\nThen the answer continues here."
    assert strip_source_sections(middle) == middle


@pytest.mark.asyncio
async def test_default_edit_removes_model_sources_and_appends_one_compact_section(
    monkeypatch, _state,
):
    answer = (
        "پاسخ فارسی با یک یافته مهم و استناد https://inline.example/ref.\n\n"
        "منابع برای جزئیات بیشتر:\n"
        "- منبع مدل — https://model.example/one\n"
        "- منبع دوم — https://model.example/two"
    )
    result = _web_result(answer)
    event, _client, _engine, _store = await _drive_execute(
        monkeypatch, result, mode="default-edit", prompt="سؤال فارسی",
    )
    final_call = event.edit_calls[-1]
    text = final_call["text"]
    assert "پاسخ فارسی با یک یافته مهم" in text
    assert "https://inline.example/ref" in text
    assert "منابع" not in text
    assert "منبع مدل" not in text
    assert "model.example" not in text
    assert text.count("Sources") == 1
    assert text.count("─────────") == 1
    assert "Source A" in text and "Source B" in text and "Fetched Page" in text
    assert "https://example.com/a" not in text
    assert "https://example.org/b" not in text
    assert "https://fetched.example/final" not in text
    assert "more in Sources" not in text
    assert final_call["link_preview"] is False
    entities = final_call.get("formatting_entities") or []
    assert len(entities) == 3
    labels = ["Source A", "Source B", "Fetched Page"]
    urls = [
        "https://example.com/a",
        "https://example.org/b",
        "https://fetched.example/final",
    ]
    for entity, label, url in zip(entities, labels, urls):
        assert isinstance(entity, tl_types.MessageEntityTextUrl)
        assert entity.url == url
        assert _decode_utf16_slice(text, entity.offset, entity.length) == label


@pytest.mark.asyncio
async def test_default_edit_without_sources_omits_separator_and_section(
    monkeypatch, _state,
):
    result = EngineResult(
        success=True,
        response=(
            "Direct answer.\n\n"
            "Sources:\n- Model source — https://model.example/a"
        ),
        metadata={"tool_results": []},
    )
    event, _client, _engine, _store = await _drive_execute(
        monkeypatch, result, mode="default-edit",
    )
    final_call = event.edit_calls[-1]
    text = final_call["text"]
    assert "Direct answer." in text
    assert "Sources" not in text
    assert "─────────" not in text
    assert "model.example" not in text
    assert "more in Sources" not in text


@pytest.mark.asyncio
async def test_replace_removes_model_sources_and_keeps_sources_button(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    answer = (
        "Replace answer cites https://inline.example/ref.\n\n"
        "Sources:\n"
        "- Model A — https://model.example/one\n"
        "- Model B — https://model.example/two\n\n"
        "+2 more in Sources"
    )
    result = _web_result(answer)
    event, client, _engine, store = await _drive_execute(
        monkeypatch, result, mode="replace", helper=helper, client=client,
    )
    final = helper.inline_edits[-1]
    text = final["text"]
    assert "Replace answer" in text
    assert "https://inline.example/ref" in text
    assert "Sources" not in text
    assert "منابع" not in text
    assert "more in Sources" not in text
    assert "model.example" not in text
    assert "https://example.com/a" not in text
    assert "https://fetched.example/final" not in text
    assert final["link_preview"] is False
    assert client.inline_sent and final["message_id"] == client.inline_sent[0]["id"]
    parsed = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])
    record = list(parsed["requests"].values())[-1]
    _assert_compact_answer_keyboard(final["buttons"], record["id"])
    source_text, source_rows = chat_interaction.reply_sources_view(record, 0)
    assert "Stored source records: 3" in source_text
    assert _button_urls(source_rows) == [
        "https://example.com/a",
        "https://example.org/b",
        "https://fetched.example/final",
    ]
    assert event.edits == []


@pytest.mark.parametrize(
    ("prefix", "action"),
    [
        ("action:ai_reply_continue:", "continue_search"),
        ("action:ai_reply_wrong:", "answer_is_wrong"),
    ],
)
@pytest.mark.asyncio
async def test_replace_followups_remove_model_sources_and_keep_records(
    monkeypatch, _state, prefix, action,
):
    handle, helper, client = await _completed_replace(monkeypatch, _state)
    rid = handle.request_id
    panel_id = handle.helper_message_id
    payload = _payload_from_final_panel(helper, prefix)
    answer = (
        f"{action} answer cites https://inline.example/{action}.\n\n"
        "منبع: [منبع مدل](https://model.example/followup)، "
        "[منبع دوم](https://model.example/second "
        "[منبع سوم](https://model.example/third"
    )
    engine = _FollowupEngine([
        _web_result(
            answer,
            sources=[{
                "title": "Follow Up Source",
                "url": "https://followup.example/new",
            }],
        ),
    ])
    _install_followup_engine(monkeypatch, engine)
    edits_before = len(helper.inline_edits)

    event = await _click_callback_payload(payload, panel_id)
    await _wait_followups(rid)

    assert event.answered == 1
    assert engine.calls == 1
    new_edits = helper.inline_edits[edits_before:]
    for edit in new_edits:
        assert edit["message_id"] == panel_id
        assert edit["inline_id"].id == panel_id
        assert edit["link_preview"] is False
        _assert_compact_answer_keyboard(edit["buttons"], rid)
    text = new_edits[-1]["text"]
    assert f"{action} answer" in text
    assert f"https://inline.example/{action}" in text
    assert "Sources" not in text
    assert "منابع" not in text
    assert "منبع:" not in text
    assert "more in Sources" not in text
    assert "model.example" not in text
    assert "منبع مدل" not in text
    assert "https://followup.example/new" not in text
    assert "Follow Up Source" not in text
    assert "https://example.com/a" not in text
    assert len(client.inline_sent) == 1

    record = await chat_interaction.get_request(rid)
    assert record["status"] == "completed"
    assert "https://followup.example/new" in [s["url"] for s in record["sources"]]
    _sources_text, source_rows = chat_interaction.reply_sources_view(record, 0)
    urls = _button_urls(source_rows)
    assert "https://followup.example/new" in urls
    assert "https://example.com/a" in urls
    assert "https://fetched.example/final" in urls


@pytest.mark.asyncio
async def test_strip_source_sections_removes_inline_malformed_source_paragraphs():
    from backend.ai.tools.delivery import strip_source_sections

    body = "پاسخ اصلی با استناد به https://inline.example/ref و منبع [1]."
    variants = [
        body
        + "\n\nمنبع: [خبرگزاری نمونه](https://model.example/one)، "
        "[وب‌سایت دوم](https://model.example/two "
        "[گزارش سوم](https://model.example/three",
        body
        + "\n\nمنابع: [خبرگزاری اول](https://model.example/a) "
        "[خبرگزاری دوم](https://model.example/b",
        body
        + "\n\n**منابع برای جزئیات بیشتر:** "
        "[خبرگزاری](https://model.example/a)",
        body
        + "\n\nSources: [First](https://model.example/a), "
        "[Second](https://model.example/b",
        body + "\n\nSources.\n- First — https://model.example/a",
        body + "\n\nمنابع.\n- خبرگزاری — https://model.example/a",
    ]
    for answer in variants:
        assert strip_source_sections(answer) == body

    inline_pointer = (
        body + "\n\nبرای جزئیات بیشتر به منبع [1] مراجعه کنید."
    )
    assert strip_source_sections(inline_pointer) == inline_pointer
    trailing_citation = body + "\n\nمنبع: [1]"
    assert strip_source_sections(trailing_citation) == trailing_citation


@pytest.mark.asyncio
async def test_default_edit_removes_inline_source_paragraph_with_malformed_link(
    monkeypatch, _state,
):
    answer = (
        "پاسخ اصلی با استناد مستقیم به https://inline.example/ref و منبع [1].\n\n"
        "منبع: [خبرگزاری نمونه](https://model.example/one)، "
        "[وب‌سایت دوم](https://model.example/two "
        "[گزارش سوم](https://model.example/three"
    )
    result = _web_result(answer)
    event, _client, _engine, _store = await _drive_execute(
        monkeypatch, result, mode="default-edit", prompt="سؤال فارسی",
    )
    final_call = event.edit_calls[-1]
    text = final_call["text"]
    assert "پاسخ اصلی" in text
    assert "https://inline.example/ref" in text
    assert "منبع [1]" in text
    assert "منبع:" not in text
    assert "خبرگزاری نمونه" not in text
    assert "model.example" not in text
    assert text.count("Sources") == 1
    assert text.count("─────────") == 1
    assert "Source A" in text and "Source B" in text and "Fetched Page" in text
    assert "https://example.com/a" not in text
    assert "https://example.org/b" not in text
    assert "https://fetched.example/final" not in text
    assert final_call["link_preview"] is False
    labels = ["Source A", "Source B", "Fetched Page"]
    urls = [
        "https://example.com/a",
        "https://example.org/b",
        "https://fetched.example/final",
    ]
    entities = final_call.get("formatting_entities") or []
    assert len(entities) == len(urls)
    for entity, label, url in zip(entities, labels, urls):
        assert isinstance(entity, tl_types.MessageEntityTextUrl)
        assert entity.url == url
        assert _decode_utf16_slice(text, entity.offset, entity.length) == label


@pytest.mark.asyncio
async def test_replace_removes_inline_source_paragraph_with_malformed_link(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    answer = (
        "Replace answer cites https://inline.example/ref.\n\n"
        "منبع: [خبرگزاری نمونه](https://model.example/one)، "
        "[وب‌سایت دوم](https://model.example/two "
        "[گزارش سوم](https://model.example/three"
    )
    result = _web_result(answer)
    event, client, _engine, store = await _drive_execute(
        monkeypatch, result, mode="replace", helper=helper, client=client,
    )
    final = helper.inline_edits[-1]
    text = final["text"]
    assert "Replace answer" in text
    assert "https://inline.example/ref" in text
    assert "منبع:" not in text
    assert "خبرگزاری نمونه" not in text
    assert "Sources" not in text
    assert "─────────" not in text
    assert "model.example" not in text
    assert "https://example.com/a" not in text
    assert final["link_preview"] is False
    parsed = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])
    record = list(parsed["requests"].values())[-1]
    _assert_compact_answer_keyboard(final["buttons"], record["id"])
    source_text, source_rows = chat_interaction.reply_sources_view(record, 0)
    assert "Stored source records: 3" in source_text
    assert _button_urls(source_rows) == [
        "https://example.com/a",
        "https://example.org/b",
        "https://fetched.example/final",
    ]
    assert event.edits == []
