"""Per-chat AI interaction modes — storage, delivery safety and callbacks.

No live Telegram is used. Covers the durable ``bot_settings`` documents,
Helper-Bot transport ordering, prompt preservation, exact chat/message
binding, source buttons from real result records, hybrid/edit behavior and
chat-bound idempotent callbacks through the existing registries.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.ai import chat_interaction, chat_modes
from backend.ai.engine.result import EngineResult
from backend.ai.tools import delivery as delivery_mod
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


def _button_data(rows) -> list[str]:
    result = []
    for button in _flat_buttons(rows):
        raw = getattr(button, "data", b"")
        if isinstance(raw, bytes):
            result.append(raw.decode("utf-8", "replace"))
        else:
            result.append(str(raw or ""))
    return result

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
        self.deleted: list[tuple[int, list[int]]] = []
        self.fail_send = False
        self.fail_edit = False
        self.fail_delete = False
        self.events = events if events is not None else []

    async def send_message(self, chat_id, text, buttons=None):
        if self.fail_send:
            raise RuntimeError("helper send failed")
        self.events.append("helper_send")
        self._next_id += 1
        item = {
            "id": self._next_id, "chat_id": chat_id, "text": text,
            "buttons": buttons,
        }
        self.sent.append(item)
        return SimpleNamespace(id=item["id"], chat_id=chat_id)

    async def edit_message(self, chat_id, msg_id, text, buttons=None):
        if self.fail_edit:
            raise RuntimeError("helper edit failed")
        self.events.append("helper_edit")
        self.edits.append({
            "chat_id": chat_id, "message_id": msg_id, "text": text,
            "buttons": buttons,
        })

    async def delete_messages(self, chat_id, ids):
        if self.fail_delete:
            raise RuntimeError("helper delete failed")
        self.events.append("helper_delete")
        self.deleted.append((chat_id, list(ids)))


class _SelfClient:
    def __init__(self, events: list[str] | None = None):
        self._next_id = 8000
        self.deleted: list[tuple[int, list[int]]] = []
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.fail_edit = False
        self.events = events if events is not None else []

    async def delete_messages(self, chat_id, ids):
        self.events.append("delete_original")
        self.deleted.append((chat_id, list(ids)))

    async def edit_message(self, chat_id, msg_id, text, buttons=None, **kwargs):
        if self.fail_edit:
            raise RuntimeError("self edit failed")
        self.events.append("self_edit")
        item = {
            "chat_id": chat_id, "message_id": msg_id,
            "text": text, "buttons": buttons,
        }
        self.edits.append(item)
        return SimpleNamespace(id=msg_id)

    async def send_message(self, chat_id, text, reply_to=None):
        self._next_id += 1
        item = {
            "id": self._next_id, "chat_id": chat_id, "text": text,
            "reply_to": reply_to,
        }
        self.sent.append(item)
        self.events.append("self_send")
        return SimpleNamespace(id=item["id"])


class _InlineFlow:
    """Simulates the existing helper inline-query flow with the real builder."""

    def __init__(self, client: _SelfClient, events: list[str] | None = None):
        self.client = client
        self.sent: list[dict] = []
        self.fail = False
        self.events = events if events is not None else []

    async def trigger(self, self_client, chat_id, query):
        if self.fail:
            return False, chat_id, 0, ""
        panel_id, _sep, extra = str(query).partition(":")
        if panel_id != chat_interaction.INLINE_QUERY_PREFIX:
            return False, chat_id, 0, ""
        results = await ai_chat_mode._ai_reply_inline_builder(None, extra)
        if not results:
            return False, chat_id, 0, ""
        message = results[0].send_message
        rows = getattr(getattr(message, "reply_markup", None), "rows", None) or []
        self.events.append("inline_send")
        self.client._next_id += 1
        msg_id = self.client._next_id
        self.sent.append({
            "id": msg_id, "chat_id": chat_id,
            "text": message.message, "rows": rows,
        })
        return True, chat_id, msg_id, ""


class _Event:
    def __init__(self, chat_id=CHAT, message_id=MSG, events=None):
        self.chat_id = chat_id
        self.message = SimpleNamespace(id=message_id)
        self.chat = SimpleNamespace(title="Test Chat", username="")
        self.edits: list = []
        self.edit_buttons: list = []
        self.replies: list = []
        self.reply_ids: list[int] = []
        self.deleted = 0
        self.events = events if events is not None else []
        self._reply_next = 9000

    async def edit(self, text=None, buttons=None, **kwargs):
        self.edits.append(text)
        self.edit_buttons.append(buttons)
        if text and isinstance(text, str):
            self.events.append("original_edit")

    async def reply(self, text=None, buttons=None, **kwargs):
        self.replies.append(text)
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


@pytest.fixture(autouse=True)
def _state(monkeypatch):
    store = _Store()
    monkeypatch.setattr(db_client, "settings_document_state", store.read)
    monkeypatch.setattr(db_client, "settings_document_write", store.write)
    old_owner = inline_engine.get_owner_id()
    old_self_client = inline_engine.get_self_client()
    inline_engine.set_owner_id(OWNER)
    inline_engine.set_self_client(None)
    chat_modes.reset_for_tests()
    chat_interaction.reset_for_tests()
    lifecycle_mod.get_lifecycle().sessions.clear_all()
    panels_mod.get_lifecycle().sessions.clear_all()
    try:
        from backend.ai.context.reply_resolver import get_resolver
        get_resolver().clear()
    except Exception:
        pass
    yield store
    inline_engine.set_owner_id(old_owner)
    inline_engine.set_self_client(old_self_client)
    chat_modes.reset_for_tests()
    chat_interaction.reset_for_tests()
    lifecycle_mod.get_lifecycle().sessions.clear_all()
    panels_mod.get_lifecycle().sessions.clear_all()


def _install_helper(monkeypatch, helper):
    monkeypatch.setattr(helper_client_mod, "get_client", lambda: helper)


def _install_inline(monkeypatch, client, events=None) -> _InlineFlow:
    flow = _InlineFlow(client, events)
    inline_engine.set_self_client(client)
    monkeypatch.setattr(inline_engine, "trigger", flow.trigger)
    return flow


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


async def _drive_execute(monkeypatch, result, *, mode, helper=None, event=None,
                         client=None, prompt=PROMPT, inline_fail=False):
    import backend.bot.handlers.ai_unified as ai_unified

    store = _Store()
    monkeypatch.setattr(db_client, "settings_document_state", store.read)
    monkeypatch.setattr(db_client, "settings_document_write", store.write)
    chat_modes.reset_for_tests()
    chat_interaction.reset_for_tests()
    # Store through the same patched store.
    if mode == "default-edit":
        await chat_modes.set_default(chat_modes.MODE_EDIT)
    else:
        await chat_modes.set_default(chat_modes.MODE_EDIT)
        ok, _ = await chat_modes.set_chat_mode(CHAT, mode)
        assert ok
    _install_helper(monkeypatch, helper)
    event = event or _Event()
    client = client or _SelfClient()
    store.flow = _install_inline(monkeypatch, client, store.events)
    store.flow.fail = inline_fail
    fake_engine = _Engine(result)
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
async def test_default_mode_is_edit_without_stored_document(_state):
    info = await chat_modes.resolve_mode(CHAT)
    assert info["mode"] == "edit"
    assert info["source"] == "default"


@pytest.mark.asyncio
async def test_global_default_and_chat_override_persist_and_reload(_state):
    ok, _ = await chat_modes.set_default("hybrid")
    assert ok
    ok, _ = await chat_modes.set_chat_mode(CHAT, "replace", title="Team Chat")
    assert ok
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "replace"
    assert (await chat_modes.resolve_mode(OTHER_CHAT))["mode"] == "hybrid"
    assert chat_modes.chat_title(CHAT) == "Team Chat"
    assert chat_modes.DOCUMENT_KEY in _state.docs

    chat_modes.reset_for_tests()
    loaded = await chat_modes.load()
    assert loaded["default"] == "hybrid"
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "replace"

    ok, _ = await chat_modes.set_chat_mode(CHAT, "inherit")
    assert ok
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "hybrid"
    assert (await chat_modes.resolve_mode(CHAT))["override"] == ""
    assert chat_modes.list_configured_chats() == []


@pytest.mark.asyncio
async def test_invalid_values_and_unreadable_store_fail_closed(_state):
    assert (await chat_modes.set_default("bogus"))[0] is False
    assert (await chat_modes.set_chat_mode(CHAT, "bogus"))[0] is False
    assert (await chat_modes.set_chat_mode(0, "edit"))[0] is False

    _state.readable = False
    chat_modes.reset_for_tests()
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "edit"
    assert (await chat_modes.set_default("replace"))[0] is False
    assert (await chat_modes.set_chat_mode(CHAT, "replace"))[0] is False
    assert chat_modes.list_configured_chats() == []


@pytest.mark.asyncio
async def test_more_than_twenty_configured_chats_are_all_kept(_state):
    chat_ids = [-1001000 - index for index in range(25)]
    for index, chat_id in enumerate(chat_ids):
        ok, _ = await chat_modes.set_chat_mode(
            chat_id, ("edit", "replace", "hybrid")[index % 3],
            title=f"Chat {index:02d}",
        )
        assert ok
    listed = chat_modes.list_configured_chats()
    assert len(listed) == 25
    assert {item["chat_id"] for item in listed} == set(chat_ids)
    saved = json.loads(_state.docs[chat_modes.DOCUMENT_KEY])
    assert len(saved["chats"]) == 25
    for index, chat_id in enumerate(chat_ids):
        expected = ("edit", "replace", "hybrid")[index % 3]
        assert (await chat_modes.resolve_mode(chat_id))["mode"] == expected


@pytest.mark.asyncio
async def test_snapshot_does_not_change_when_mode_changes_later(_state):
    await chat_modes.set_chat_mode(CHAT, "replace")
    snapshot = await chat_modes.resolve_mode(CHAT)
    assert snapshot["mode"] == "replace"
    await chat_modes.set_chat_mode(CHAT, "hybrid")
    assert snapshot["mode"] == "replace"
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "hybrid"


# ── replace safety and ordering ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_register_persists_before_helper_send_and_original_delete(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    flow = _install_inline(monkeypatch, client, _state.events)
    event = _Event(events=_state.events)

    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=event, client=client,
    )
    assert handle is not None
    events = _state.events
    first_register_write = events.index(f"write:{chat_interaction.DOCUMENT_KEY}")
    inline_send = events.index("inline_send")
    delete_original = events.index("delete_original")
    assert first_register_write < inline_send < delete_original
    assert client.deleted == [(CHAT, [MSG])]
    assert handle.original_deleted is True
    assert flow.sent[0]["chat_id"] == CHAT
    assert PROMPT.split("\n")[0] in flow.sent[0]["text"]
    assert helper.sent == []
    record = await chat_interaction.get_request(handle.request_id)
    assert record["prompt"] == PROMPT
    assert record["message_id"] == MSG
    assert record["original_deleted"] is True
    assert record["transport"] == "inline"
    assert record["helper_message_ids"] == [flow.sent[0]["id"]]
    rows = flow.sent[0]["rows"]
    assert len(rows) == 2
    assert len(rows[0].buttons) == 3
    assert len(rows[1].buttons) == 2


@pytest.mark.asyncio
async def test_replace_registration_failure_keeps_original_prompt(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    flow = _install_inline(monkeypatch, client, _state.events)
    _state.write_ok = False
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is None
    assert flow.sent == []
    assert helper.sent == []
    assert client.deleted == []
    assert chat_interaction.DOCUMENT_KEY not in _state.docs


@pytest.mark.asyncio
async def test_replace_helper_handoff_persist_failure_keeps_original(
    monkeypatch, _state, caplog,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    flow = _install_inline(monkeypatch, client, _state.events)

    # Registration write succeeds; the next write (helper handoff) fails.
    real_write = _state.write
    calls = {"count": 0}

    async def flaky_write(key, value):
        calls["count"] += 1
        if calls["count"] > 1:
            return False
        return await real_write(key, value)

    monkeypatch.setattr(db_client, "settings_document_write", flaky_write)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is None
    assert len(flow.sent) == 1
    assert client.deleted == [(CHAT, [flow.sent[0]["id"]])]
    assert helper.deleted == []
    # The registered record still holds the full prompt.
    parsed = json.loads(_state.docs[chat_interaction.DOCUMENT_KEY])
    records = list(parsed["requests"].values())
    assert records[0]["prompt"] == PROMPT
    assert records[0]["status"] == "registered"


@pytest.mark.asyncio
async def test_replace_helper_send_failure_falls_back_to_edit_and_keeps_prompt(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    event, client, _engine, store = await _drive_execute(
        monkeypatch, EngineResult(success=True, response="Edit fallback answer"),
        mode="replace", helper=helper, client=client, inline_fail=True,
    )
    assert client.deleted == []
    assert event.deleted == 0
    assert store.flow.sent == []
    assert helper.sent == []
    assert any("Edit fallback answer" in str(text) for text in event.edits)
    parsed = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])
    records = list(parsed["requests"].values())
    assert records and records[0]["prompt"] == PROMPT
    assert records[0]["mode"] == "replace"


@pytest.mark.asyncio
async def test_replace_success_uses_helper_and_source_buttons(monkeypatch, _state):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    flow = _install_inline(monkeypatch, client, _state.events)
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
    assert delivery.message_ids == (handle.helper_message_id,)
    assert client.edits, "Working message must be edited in place"
    last = client.edits[-1]
    assert last["message_id"] == handle.helper_message_id
    assert "Final" in last["text"] and "answer" in last["text"]
    # Sources are inside the same final message text AND stored from real
    # result records; no separate Helper/self message is sent.
    for url in (
        "https://example.com/a", "https://example.org/b",
        "https://fetched.example/final",
    ):
        assert url in last["text"]
    assert helper.sent == []
    assert helper.edits == []
    assert client.sent == []
    record = await chat_interaction.get_request(handle.request_id)
    urls = [s["url"] for s in record["sources"]]
    assert urls == [
        "https://example.com/a",
        "https://example.org/b",
        "https://fetched.example/final",
    ]
    assert record["rendered_chunks"] == [last["text"]]
    assert record["status"] == "completed"
    assert record["prompt"] == PROMPT
    session = lifecycle_mod.get_lifecycle().sessions.get(
        CHAT, handle.helper_message_id,
    )
    assert session is not None


@pytest.mark.asyncio
async def test_replace_final_helper_failure_uses_self_fallback_and_keeps_prompt(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    _install_inline(monkeypatch, client, _state.events)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    client.fail_edit = True
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text="Must not be lost",
        result=_web_result("Must not be lost"), event=_Event(), client=client,
    )
    assert delivery.success is True
    assert len(client.sent) == 1
    assert "Must not be lost" in client.sent[0]["text"]
    assert client.sent[0]["chat_id"] == CHAT
    assert delivery.message_ids == (client.sent[0]["id"],)
    record = await chat_interaction.get_request(handle.request_id)
    assert record["prompt"] == PROMPT
    assert record["status"] == "failed"
    # The placeholder prompt is still there, never deleted on failure.
    assert helper.deleted == []
    assert client.deleted == [(CHAT, [MSG])]  # only the original was deleted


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
    flow = store.flow
    assert flow.sent and PROMPT.split("\n")[0] in flow.sent[0]["text"]
    placeholder_id = flow.sent[0]["id"]
    assert client.edits and client.edits[-1]["message_id"] == placeholder_id
    assert "Hello from replacement" in client.edits[-1]["text"]
    assert client.sent == []
    assert helper.sent == []
    assert helper.edits == []
    parsed = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])
    record = list(parsed["requests"].values())[-1]
    assert record["status"] == "completed"
    assert record["prompt"] == PROMPT
    assert record["message_id"] == MSG
    assert record["transport"] == "inline"
    assert record["helper_message_ids"] == [placeholder_id]
    assert record["answer_message_id"] == placeholder_id


@pytest.mark.asyncio
async def test_replace_failure_path_edits_helper_not_original(monkeypatch, _state):
    from backend.bot.handlers import ai_unified

    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    result = EngineResult(
        success=False, errors=["provider exploded"], response="",
        metadata={"tool_results": []},
    )
    # Engine failure path calls deliver_failure on the helper placeholder.
    event, client, _engine, _store = await _drive_execute(
        monkeypatch, result, mode="replace", helper=helper, client=client,
    )
    assert client.deleted == [(CHAT, [MSG])]
    assert event.edits == []
    flow = _store.flow
    assert client.edits and client.edits[-1]["message_id"] == flow.sent[0]["id"]
    assert "provider exploded" in client.edits[-1]["text"]


# ── hybrid and edit behavior ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_hybrid_preserves_original_delivers_reply_and_companion(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    result = _web_result("Hybrid normal answer")
    event, client, _engine, store = await _drive_execute(
        monkeypatch, result, mode="hybrid", helper=helper, client=client,
    )
    assert event.edits == []
    assert len(event.replies) == 1
    assert "Hybrid normal answer" in event.replies[0]
    assert client.deleted == []
    assert helper.sent, "companion panel must be sent through Helper Bot"
    companion = helper.sent[0]
    assert companion["chat_id"] == CHAT
    assert "Request" in companion["text"]
    rows = companion["buttons"]
    assert len(rows) == 2 and len(rows[0]) == 3 and len(rows[1]) == 2
    datas = _button_data(rows)
    assert any("ai_reply_sources:" in d for d in datas)
    assert any("ai_reply_continue:" in d for d in datas)
    assert any("ai_reply_wrong:" in d for d in datas)
    parsed = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])
    record = list(parsed["requests"].values())[-1]
    assert record["mode"] == "hybrid"
    assert record["transport"] == "helper"
    assert record["helper_message_ids"] == [companion["id"]]
    assert record["answer_message_id"] == event.reply_ids[0]
    assert [s["url"] for s in record["sources"]][0] == "https://example.com/a"
    assert record["prompt"] == PROMPT
    # ReplyResolver is registered with the actual new reply message, not the original.
    from backend.ai.context.reply_resolver import get_resolver
    resolved = get_resolver().resolve(event.reply_ids[0], chat_id=CHAT)
    assert resolved is not None


@pytest.mark.asyncio
async def test_hybrid_helper_unavailable_still_delivers_answer(monkeypatch, _state):
    client = _SelfClient(_state.events)
    result = EngineResult(success=True, response="No helper needed")
    event, client, _engine, _store = await _drive_execute(
        monkeypatch, result, mode="hybrid", helper=None, client=client,
    )
    assert event.edits == []
    assert len(event.replies) == 1
    assert "No helper needed" in event.replies[0]
    assert client.deleted == []


@pytest.mark.asyncio
async def test_edit_mode_unchanged_and_edits_in_place(monkeypatch, _state):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    result = EngineResult(success=True, response="Standard answer")
    event, client, _engine, _store = await _drive_execute(
        monkeypatch, result, mode="default-edit", helper=helper, client=client,
    )
    assert event.replies == []
    assert helper.sent == []
    assert client.deleted == []
    assert any("Standard answer" in str(text) for text in event.edits)


@pytest.mark.asyncio
async def test_snapshot_mode_is_used_even_if_changed_during_request(
    monkeypatch, _state,
):
    import backend.bot.handlers.ai_unified as ai_unified

    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    event = _Event()
    await chat_modes.set_default(chat_modes.MODE_EDIT)
    await chat_modes.set_chat_mode(CHAT, "replace")
    _install_helper(monkeypatch, helper)
    flow = _install_inline(monkeypatch, client, _state.events)

    class _ChangingEngine(_Engine):
        async def execute(self, request, status_callback=None):
            await chat_modes.set_chat_mode(CHAT, "hybrid")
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
    # Request started in Replace mode and kept it, so original was deleted and
    # helper delivered the answer even though chat mode is now Hybrid.
    assert client.deleted == [(CHAT, [MSG])]
    assert event.replies == []
    assert flow.sent
    assert client.edits and "Snapshot answer" in client.edits[-1]["text"]
    assert helper.sent == []
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "hybrid"


# ── callbacks, sources and panels ───────────────────────────────────────────


async def _completed_replace(monkeypatch, _state):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    flow = _install_inline(monkeypatch, client, _state.events)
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
    return handle, flow, client, helper


@pytest.mark.asyncio
async def test_helper_callbacks_are_chat_bound_validated_and_idempotent(
    monkeypatch, _state,
):
    handle, _flow, client, _helper = await _completed_replace(monkeypatch, _state)
    rid = handle.request_id
    helper_msg = handle.helper_message_id
    callback_event = _Event(chat_id=CHAT, message_id=helper_msg)
    callback_event.message_id = helper_msg

    # Wrong chat cannot change the mode or edit the response message.
    edits_before = len(client.edits)
    ok, _detail, _text, _rows = await chat_interaction.set_reply_mode(
        rid, OTHER_CHAT, helper_msg, "hybrid",
    )
    assert ok is False
    assert len(client.edits) == edits_before
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "edit"
    assert (await chat_interaction.edit_reply_view(
        rid, OTHER_CHAT, helper_msg, "modes",
    )) is False
    assert len(client.edits) == edits_before

    # Correct chat via the handler action switches the chat's mode.
    await ai_chat_mode._ai_reply_set_mode_action(
        callback_event, f"{rid}:hybrid", CHAT,
    )
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "hybrid"
    # The active response keeps its own mode snapshot.
    record = await chat_interaction.get_request(rid)
    assert record["mode"] == "replace"
    assert "Chat interaction mode" in callback_event.edits[-1]
    assert callback_event.edit_buttons[-1] is not None
    writes_after_first = len(_state.writes)
    # Repeated same-mode callback is a no-op for storage.
    await ai_chat_mode._ai_reply_set_mode_action(
        callback_event, f"{rid}:hybrid", CHAT,
    )
    assert len(_state.writes) == writes_after_first

    # Mode view then answer view via handler actions.
    await ai_chat_mode._ai_reply_view_action(callback_event, f"{rid}:modes", CHAT)
    assert "Chat interaction mode" in callback_event.edits[-1]
    await ai_chat_mode._ai_reply_view_action(callback_event, f"{rid}:answer", CHAT)
    assert "Callback answer" in callback_event.edits[-1]

    # Sources subview uses stored real records and paginates.
    await ai_chat_mode._ai_reply_sources_action(callback_event, f"{rid}:0", CHAT)
    assert "Stored source records: 3" in callback_event.edits[-1]

    # Dismiss is chat-bound and idempotent (inline message is owned by self).
    deleted_before = list(client.deleted)
    await ai_chat_mode._ai_reply_close_action(callback_event, f"{rid}:", OTHER_CHAT)
    assert client.deleted == deleted_before
    await ai_chat_mode._ai_reply_close_action(callback_event, f"{rid}:", CHAT)
    assert client.deleted == deleted_before + [(CHAT, [helper_msg])]
    assert lifecycle_mod.get_lifecycle().sessions.get(CHAT, helper_msg) is None
    await ai_chat_mode._ai_reply_close_action(callback_event, f"{rid}:", CHAT)
    assert len(client.deleted) == len(deleted_before) + 1
    assert (await chat_interaction.edit_reply_view(
        rid, CHAT, helper_msg, "answer",
    )) is False


@pytest.mark.asyncio
async def test_sources_survive_reload_and_keep_real_urls(monkeypatch, _state):
    handle, _flow, client, _helper = await _completed_replace(monkeypatch, _state)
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
    assert all(
        url in text for url in (
            "https://example.com/a", "https://example.org/b",
            "https://fetched.example/final",
        )
    )
    assert f"action:ai_reply_sources:{rid}:0" in _button_data(rows)
    _src_text, src_rows = chat_interaction.reply_sources_view(loaded, 0)
    urls = _button_urls(src_rows)
    assert urls == [
        "https://example.com/a",
        "https://example.org/b",
        "https://fetched.example/final",
    ]
    # Reloaded record still edits through the reloaded Helper transport.
    assert await chat_interaction.edit_reply_view(
        rid, CHAT, handle.helper_message_id, "answer",
    ) is True
    assert client.edits[-1]["message_id"] == handle.helper_message_id


@pytest.mark.asyncio
async def test_record_owner_mismatch_is_rejected(monkeypatch, _state):
    handle, _flow, client, _helper = await _completed_replace(monkeypatch, _state)
    deleted_before = list(client.deleted)
    inline_engine.set_owner_id(OWNER + 1)
    try:
        assert await chat_interaction.edit_reply_view(
            handle.request_id, CHAT, handle.helper_message_id, "modes",
        ) is False
        ok, detail = await chat_interaction.close_reply_request(
            handle.request_id, CHAT, handle.helper_message_id,
        )
        assert ok is False and "does not belong" in detail
        assert client.deleted == deleted_before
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
    assert "Interaction mode" in body or "Interaction mode" in title
    assert "action:ai_chat_modes_current" in _button_data(buttons)

    event = _Event(chat_id=CHAT)
    title, body, buttons = await ai_chat_mode._ai_chat_modes_current_action(
        event, "", CHAT,
    )
    assert f"`{CHAT}`" in body
    texts = [str(getattr(b, "text", "") or "") for b in _flat_buttons(buttons)]
    assert any("Edit / Standard" in t for t in texts)
    assert any("Replace / Helper Panel" in t for t in texts)
    assert any("Hybrid / Companion Panel" in t for t in texts)
    assert "Inherit / Default" in body
    datas = _button_data(buttons)
    assert f"action:ai_chat_set_mode:{CHAT}:replace" in datas
    assert f"action:ai_chat_set_mode:{CHAT}:inherit" in datas

    await ai_chat_mode._ai_chat_set_mode_action(event, f"{CHAT}:replace", CHAT)
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "replace"
    assert (await chat_modes.resolve_mode(CHAT))["source"] == "chat"
    listed = chat_modes.list_configured_chats()
    assert listed[0]["chat_id"] == CHAT and listed[0]["mode"] == "replace"
    assert listed[0]["title"] == "Test Chat"

    await ai_chat_mode._ai_chat_set_mode_action(event, f"{CHAT}:inherit", CHAT)
    assert (await chat_modes.resolve_mode(CHAT))["source"] == "default"
    assert chat_modes.list_configured_chats() == []

    # An unconfigured arbitrary chat id cannot be changed from another chat.
    await ai_chat_mode._ai_chat_set_mode_action(
        _Event(chat_id=OTHER_CHAT), f"{OTHER_CHAT + 1}:replace", OTHER_CHAT,
    )
    assert chat_modes.list_configured_chats() == []


@pytest.mark.asyncio
async def test_global_default_action_and_inherit_option(_state):
    event = _Event(chat_id=CHAT)
    title, body, buttons = await ai_chat_mode._ai_chat_set_default_action(
        event, "hybrid", CHAT,
    )
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "hybrid"
    assert "Global default · Hybrid" in body
    await ai_chat_mode._ai_chat_set_default_action(event, "invalid", CHAT)
    assert (await chat_modes.resolve_mode(CHAT))["mode"] == "hybrid"


@pytest.mark.asyncio
async def test_manage_panel_paginates_twenty_plus_configured_chats(_state):
    chat_ids = [-1002000 - i for i in range(22)]
    for i, cid in enumerate(chat_ids):
        await chat_modes.set_chat_mode(cid, "replace" if i % 2 else "hybrid", title=f"Chat {i:02d}")
    title, body, buttons0 = await ai_chat_mode._ai_chat_modes_panel_handler(None, "")
    assert "Configured chats · 22" in body
    assert "Chat 00" in body and "Chat 07" in body and "Chat 08" not in body
    assert "panel:ai_chat_modes:page:1" in _button_data(buttons0)

    found = set()
    for page in range(3):
        _title, body, buttons = await ai_chat_mode._ai_chat_modes_panel_handler(
            None, f"page:{page}",
        )
        datas = _button_data(buttons)
        for cid in chat_ids:
            if any(f"panel:ai_chat_mode:{cid}" in d for d in datas):
                found.add(cid)
        assert "Configured chats · 22" in body
    assert found == set(chat_ids)

    # Configured chat panel exists for a stored override and switches it.
    title, body, buttons = await ai_chat_mode._ai_chat_mode_panel_handler(
        None, str(chat_ids[0]),
    )
    assert f"`{chat_ids[0]}`" in body
    assert f"action:ai_chat_set_mode:{chat_ids[0]}:edit" in _button_data(buttons)
    await ai_chat_mode._ai_chat_set_mode_action(
        _Event(chat_id=chat_ids[1]), f"{chat_ids[0]}:edit", chat_ids[1],
    )
    assert (await chat_modes.resolve_mode(chat_ids[0]))["mode"] == "edit"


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
    assert {name for name, _kw in registered["panels"]} == {
        "ai_chat_modes", "ai_chat_mode",
    }
    assert set(registered["builders"]) == {
        "ai_chat_modes", "ai_chat_mode", "ai_reply",
    }
    assert set(registered["actions"]) == {
        "ai_chat_modes_current", "ai_chat_set_default", "ai_chat_set_mode",
        "ai_reply_view", "ai_reply_sources", "ai_reply_continue",
        "ai_reply_wrong", "ai_reply_set_mode", "ai_reply_close",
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


# ── presentation fixes: inline Working, compact keyboard, single message ────


@pytest.mark.asyncio
async def test_replace_working_message_is_edited_in_place_not_replaced(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    flow = _install_inline(monkeypatch, client, _state.events)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    working_id = flow.sent[0]["id"]
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text="Same-message answer",
        result=_web_result("Same-message answer"), event=_Event(), client=client,
    )
    assert delivery.success is True
    assert delivery.message_ids == (working_id,)
    # Every edit targets the exact Working message; no separate final message.
    assert client.edits
    assert {edit["message_id"] for edit in client.edits} == {working_id}
    assert client.sent == []
    assert helper.sent == []
    assert helper.edits == []
    record = await chat_interaction.get_request(handle.request_id)
    assert record["helper_message_ids"] == [working_id]
    assert record["answer_message_id"] == working_id
    assert len(record["rendered_chunks"]) == 1


@pytest.mark.asyncio
async def test_keyboard_rows_are_compact_and_horizontal(_state):
    record = {
        "id": "abcdef1234", "chat_id": CHAT, "mode": "replace",
        "sources": [{"title": "A", "url": "https://example.com/a"}],
    }
    rows = chat_interaction.reply_answer_rows(record)
    datas = [_button_data([row]) for row in rows]
    texts = [
        str(getattr(button, "text", "") or "")
        for row in rows for button in row
    ]
    assert len(rows) == 2
    assert len(rows[0]) == 3
    assert len(rows[1]) == 2
    assert all(len(row) >= 2 for row in rows)
    assert datas[0] == [
        "action:ai_reply_sources:abcdef1234:0",
        "action:ai_reply_continue:abcdef1234",
        "action:ai_reply_wrong:abcdef1234",
    ]
    assert datas[1] == [
        "action:ai_reply_view:abcdef1234:modes",
        "action:ai_reply_close:abcdef1234",
    ]
    assert any("Sources" in text for text in texts)
    assert any("Continue Search" in text for text in texts)
    assert any("Answer Is Wrong" in text for text in texts)
    assert any("Chat mode" in text for text in texts)
    assert any("Dismiss" in text for text in texts)


@pytest.mark.asyncio
async def test_replace_preserves_rtl_question_answer_connector_and_sources(
    monkeypatch, _state,
):
    from backend.ai.context.provenance import AI_PROVENANCE_MARKER

    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    _install_inline(monkeypatch, client, _state.events)
    persian_prompt = "این موضوع را جستجو کن و خلاصه بده"
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=persian_prompt, display_prompt=persian_prompt, show_question=True,
        event=_Event(), client=client,
    )
    assert handle is not None
    await handle.deliver_success(
        user_message=persian_prompt,
        response_text="پاسخ نهایی درباره موضوع جستجو شده است.",
        result=_web_result("پاسخ نهایی درباره موضوع جستجو شده است."),
        event=_Event(), client=client,
    )
    final_text = client.edits[-1]["text"]
    assert "\u2502" in final_text  # RTL question bar
    assert "\u2518\u2500" in final_text  # RTL elbow connector
    assert "https://example.com/a" in final_text
    assert "Sources" in final_text
    assert AI_PROVENANCE_MARKER in final_text
    # Same layout as the shared answer renderer (no new connector format).
    expected_prefix = delivery_mod.render_answer_message(
        persian_prompt,
        "پاسخ نهایی درباره موضوع جستجو شده است.\n\nSources\n"
        "1. Source A — https://example.com/a\n"
        "2. Source B — https://example.org/b\n"
        "3. Fetched Page — https://fetched.example/final",
        True,
    )
    assert final_text[:40] == expected_prefix[:40]


@pytest.mark.asyncio
async def test_long_response_is_summarized_into_the_same_message(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    flow = _install_inline(monkeypatch, client, _state.events)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    working_id = flow.sent[0]["id"]
    long_answer = "Main answer finding about the search result. " + (
        "Detailed supporting evidence sentence with more content. " * 160
    )
    calls: list = []

    async def chat(messages):
        calls.append(messages)
        return SimpleNamespace(
            success=True,
            text="Main answer finding about the search result. Short summary.",
        )

    engine = SimpleNamespace(provider_manager=SimpleNamespace(chat=chat))
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text=long_answer,
        result=_web_result(long_answer), event=_Event(), client=client,
        engine=engine,
    )
    assert delivery.success is True
    assert delivery.message_ids == (working_id,)
    final_text = client.edits[-1]["text"]
    assert chat_interaction._utf16_units(final_text) <= chat_interaction.SINGLE_MESSAGE_LIMIT
    assert "Main answer finding about the search result." in final_text
    assert "Short summary." in final_text
    assert "https://example.com/a" in final_text
    assert calls, "provider summarizer must be used for an oversized answer"
    assert client.sent == []
    assert helper.sent == []
    assert len(client.edits) >= 1
    assert all(edit["message_id"] == working_id for edit in client.edits)


@pytest.mark.asyncio
async def test_long_response_deterministic_summary_fallback_keeps_sources(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _SelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    _install_inline(monkeypatch, client, _state.events)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    long_answer = "Main answer starts here.\n- Finding one\n- Finding two\n" + (
        "Extra paragraph sentence with details. " * 200
    )
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text=long_answer,
        result=_web_result(long_answer), event=_Event(), client=client,
    )
    assert delivery.success is True
    final_text = client.edits[-1]["text"]
    assert chat_interaction._utf16_units(final_text) <= chat_interaction.SINGLE_MESSAGE_LIMIT
    assert "Main answer starts here." in final_text
    assert "Finding one" in final_text
    assert "https://example.com/a" in final_text
    assert client.sent == []


def test_inline_working_result_uses_registered_builder_and_compact_rows(_state):
    async def build():
        record, _error = await chat_interaction.register_request(
            owner_id=OWNER, chat_id=CHAT, message_id=MSG,
            mode=chat_modes.MODE_REPLACE, prompt=PROMPT,
            display_prompt=PROMPT, show_question=False,
            transport=chat_interaction.TRANSPORT_INLINE,
        )
        results = await ai_chat_mode._ai_reply_inline_builder(None, record["id"])
        assert len(results) == 1
        message = results[0].send_message
        assert PROMPT.split("\n")[0] in message.message
        rows = message.reply_markup.rows
        assert len(rows) == 2 and len(rows[0].buttons) == 3 and len(rows[1].buttons) == 2
        datas = [
            button.data.decode("utf-8")
            for row in rows for button in row.buttons
        ]
        assert f"action:ai_reply_sources:{record['id']}:0" in datas
        assert f"action:ai_reply_continue:{record['id']}" in datas
        assert f"action:ai_reply_wrong:{record['id']}" in datas
        return record["id"]

    asyncio.run(build())


@pytest.mark.asyncio
async def test_continue_search_and_wrong_are_validated_and_idempotent(
    monkeypatch, _state,
):
    handle, _flow, client, _helper = await _completed_replace(monkeypatch, _state)
    rid = handle.request_id
    helper_msg = handle.helper_message_id
    callback_event = _Event(chat_id=CHAT, message_id=helper_msg)

    # Wrong chat cannot trigger a follow-up.
    await ai_chat_mode._ai_reply_continue_action(callback_event, rid, OTHER_CHAT)
    assert client.sent == []

    await ai_chat_mode._ai_reply_continue_action(callback_event, rid, CHAT)
    assert len(client.sent) == 1
    assert client.sent[0]["reply_to"] == helper_msg
    assert "Continue searching" in client.sent[0]["text"]
    record = await chat_interaction.get_request(rid)
    assert record["followup_kind"] == "continue"

    # A repeated click cannot send a second follow-up.
    await ai_chat_mode._ai_reply_continue_action(callback_event, rid, CHAT)
    assert len(client.sent) == 1
    # The other action on this resolved request is refused as well.
    await ai_chat_mode._ai_reply_wrong_action(callback_event, rid, CHAT)
    assert len(client.sent) == 1

    # A fresh response can be marked as wrong from its own request identity.
    handle2, _flow2, client2, _helper2 = await _completed_replace(
        monkeypatch, _state,
    )
    event2 = _Event(chat_id=CHAT, message_id=handle2.helper_message_id)
    await ai_chat_mode._ai_reply_wrong_action(
        event2, handle2.request_id, CHAT,
    )
    assert len(client2.sent) == 1
    assert client2.sent[0]["reply_to"] == handle2.helper_message_id
    assert "wrong" in client2.sent[0]["text"].lower()
