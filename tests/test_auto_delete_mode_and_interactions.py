"""Auto-delete timer mode selection and shared response interactions.

Covers real timer classification/lookup/caching/single-flight, automatic mode
selection (with no duration threshold), obsolete saved mode compatibility,
Default/Edit companion interactions, capability-filtered buttons for normal AI
chat, AI search and mutating/read-only tools, follow-ups on the owner's answer
message, callback authorization and Dismiss ownership.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import utils as tl_utils
from telethon.tl import functions, types as tl_types

from backend.ai import chat_interaction, chat_modes, content_language
from backend.ai.engine.result import EngineResult
from backend.bot.handlers import ai_chat_mode
from backend.db import client as db_client
from backend.helper import inline_engine, lifecycle as lifecycle_mod
from backend.helper import panels as panels_mod
from backend.telegram_api import auto_delete
from tests.test_chat_interaction_modes import (
    CHAT,
    MSG,
    OTHER_CHAT,
    OWNER,
    PROMPT,
    _button_data,
    _button_rows,
    _button_texts,
    _button_urls,
    _Engine,
    _Event,
    _FollowupEngine,
    _HelperClient,
    _SelfClient,
    _Store,
    _install_followup_engine,
    _install_helper,
    _install_inline_trigger,
    _wait_followups,
    _web_result,
)

RID = "abcdef1234"
SOURCE_RESULTS = [
    {"title": "Source A", "url": "https://example.com/a"},
    {"title": "Bad", "url": "javascript:alert(1)"},
    {"title": "Source B", "url": "https://example.org/b"},
    {"title": "Duplicate", "url": "https://example.com/a"},
]


class _RecordingSelfClient(_SelfClient):
    async def edit_message(self, chat_id, msg_id, text=None, *, message=None, buttons=None, **kwargs):
        result = await super().edit_message(
            chat_id, msg_id, text=text, message=message, buttons=buttons, **kwargs,
        )
        self.edits[-1]["formatting_entities"] = kwargs.get("formatting_entities")
        self.edits[-1]["link_preview"] = kwargs.get("link_preview")
        return result


class _TimerClient(_RecordingSelfClient):
    """Self client double that also answers the real auto-delete RPC."""

    def __init__(
        self,
        ttl=0,
        *,
        fail: BaseException | None = None,
        delay=None,
        dialogs_missing: bool = False,
        events=None,
    ):
        super().__init__(events)
        self.ttl = ttl
        self.fail = fail
        self.delay = delay
        self.dialogs_missing = dialogs_missing
        self.calls = 0
        self.requests: list = []

    async def get_input_entity(self, chat_id):
        real_id, ptype = tl_utils.resolve_id(chat_id)
        if ptype is tl_types.PeerChannel:
            return tl_types.InputPeerChannel(channel_id=real_id, access_hash=12345)
        if ptype is tl_types.PeerChat:
            return tl_types.InputPeerChat(chat_id=real_id)
        return tl_types.InputPeerUser(user_id=real_id, access_hash=12345)

    async def __call__(self, request):
        self.calls += 1
        self.requests.append(request)
        if self.delay is not None:
            await self.delay()
        if self.fail is not None:
            raise self.fail
        if self.dialogs_missing:
            return SimpleNamespace(dialogs=[])
        real_id, ptype = tl_utils.resolve_id(CHAT)
        if ptype is tl_types.PeerChannel:
            peer = tl_types.PeerChannel(channel_id=real_id)
        elif ptype is tl_types.PeerChat:
            peer = tl_types.PeerChat(chat_id=real_id)
        else:
            peer = tl_types.PeerUser(user_id=real_id)
        return SimpleNamespace(
            dialogs=[SimpleNamespace(peer=peer, ttl_period=self.ttl)],
        )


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
    auto_delete.reset_cache_for_tests()
    chat_interaction._last_self_client = None
    monkeypatch.setattr(chat_interaction, "INLINE_ID_WAIT_S", 0.1)
    lifecycle_mod.get_lifecycle().sessions.clear_all()
    panels_mod.get_lifecycle().sessions.clear_all()
    ai_chat_mode.register(None, OWNER)
    _install_inline_trigger(monkeypatch)
    yield store
    inline_engine.set_owner_id(old_owner)
    chat_modes.reset_for_tests()
    chat_interaction.reset_for_tests()
    content_language.reset_for_tests()
    auto_delete.reset_cache_for_tests()
    chat_interaction._last_self_client = None
    lifecycle_mod.get_lifecycle().sessions.clear_all()
    panels_mod.get_lifecycle().sessions.clear_all()


async def _run_ai(
    monkeypatch,
    result,
    *,
    helper=None,
    client=None,
    event=None,
    prompt=PROMPT,
    engine=None,
):
    import backend.bot.handlers.ai_unified as ai_unified
    import backend.runtime.task_guard as task_guard

    _install_helper(monkeypatch, helper)
    event = event or _Event()
    client = client or _TimerClient(604800)
    fake_engine = engine or _Engine(result)
    monkeypatch.setattr(ai_unified, "_engine", fake_engine)
    monkeypatch.setattr(ai_unified, "_restore_config", AsyncMock(return_value=None))
    monkeypatch.setattr(
        ai_unified, "_load_telegram_chat_context", AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "backend.ai.config_store.record_request", AsyncMock(return_value=None),
    )
    original_guard = task_guard.guarded_create_task
    task_guard.guarded_create_task = lambda coro, **kw: coro.close()
    try:
        await ai_unified._execute_ai(
            event, owner_id=OWNER, prompt_text=prompt, trigger_word="Nova",
            tz_str="UTC", client=client,
        )
    finally:
        task_guard.guarded_create_task = original_guard
    return event, client, fake_engine


def _last_interaction_record(store) -> dict:
    parsed = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])
    return list(parsed["requests"].values())[-1]


def _tool_result(*names: str, response: str = "Answer") -> EngineResult:
    entries = []
    for name in names:
        if name == "web_search":
            data = {"results": SOURCE_RESULTS}
        elif name == "web_fetch":
            data = {
                "url": "https://fetched.example/page",
                "final_url": "https://fetched.example/final",
                "title": "Fetched Page",
            }
        else:
            data = {}
        entries.append({"tool_name": name, "success": True, "data": data})
    return EngineResult(
        success=True, provider="dummy", model="dummy", response=response,
        metadata={"tool_results": entries},
    )


def _rows_for(result=None, *, sources=None):
    caps = chat_interaction.interaction_capabilities(result, sources=sources)
    record = {
        "id": RID,
        "mode": chat_modes.MODE_REPLACE,
        "capabilities": caps,
        "sources": sources or [],
        "rendered_chunks": ["Answer"],
        "response_text": "Answer",
    }
    return caps, chat_interaction.reply_answer_rows(record)


# ── Auto-delete timer detection ─────────────────────────────────────────────


def test_auto_delete_classifies_without_duration_threshold():
    assert auto_delete.classify_auto_delete_period(None) == auto_delete.AutoDeleteInfo(
        "disabled", 0,
    )
    assert auto_delete.classify_auto_delete_period(0) == auto_delete.AutoDeleteInfo(
        "disabled", 0,
    )
    for period in (1, 5, 30, 60, 300, 3600, 86400, 604800, 315360000):
        info = auto_delete.classify_auto_delete_period(period)
        assert info.state == "active" and info.period == period
    for invalid in (-1, True, "60", 1.5):
        info = auto_delete.classify_auto_delete_period(invalid)
        assert info.state == "unknown" and info.period is None


@pytest.mark.asyncio
async def test_auto_delete_reads_peer_dialogs_and_caches_result():
    client = _TimerClient(604800)
    info = await auto_delete.get_chat_auto_delete(client, CHAT)
    assert info == auto_delete.AutoDeleteInfo("active", 604800)
    assert client.calls == 1
    request = client.requests[0]
    assert isinstance(request, functions.messages.GetPeerDialogsRequest)
    assert len(request.peers) == 1
    assert isinstance(request.peers[0], tl_types.InputDialogPeer)
    assert isinstance(request.peers[0].peer, tl_types.InputPeerChannel)
    # A second lookup inside the TTL uses the cache: no repeated RPC.
    assert await auto_delete.get_chat_auto_delete(client, CHAT) == info
    assert client.calls == 1


@pytest.mark.asyncio
async def test_auto_delete_disabled_unknown_failure_and_missing_dialog():
    auto_delete.reset_cache_for_tests()
    disabled = await auto_delete.get_chat_auto_delete(_TimerClient(0), CHAT)
    assert disabled == auto_delete.AutoDeleteInfo("disabled", 0)

    auto_delete.reset_cache_for_tests()
    failing_client = _TimerClient(fail=ConnectionError("rpc down"))
    unknown = await auto_delete.get_chat_auto_delete(failing_client, CHAT)
    assert unknown.state == "unknown" and unknown.period is None
    assert failing_client.calls == 1
    # Unknown outcomes use a short negative cache too.
    assert (await auto_delete.get_chat_auto_delete(failing_client, CHAT)).state == "unknown"
    assert failing_client.calls == 1

    auto_delete.reset_cache_for_tests()
    missing = await auto_delete.get_chat_auto_delete(
        _TimerClient(60, dialogs_missing=True), CHAT,
    )
    assert missing.state == "unknown"

    auto_delete.reset_cache_for_tests()
    negative = await auto_delete.get_chat_auto_delete(_TimerClient(-3), CHAT)
    assert negative.state == "unknown"


@pytest.mark.asyncio
async def test_auto_delete_single_flight_collapses_concurrent_lookups():
    gate = asyncio.Event()
    started = asyncio.Event()

    async def delay():
        started.set()
        await gate.wait()

    client = _TimerClient(120, delay=delay)
    tasks = [
        asyncio.create_task(auto_delete.get_chat_auto_delete(client, CHAT))
        for _ in range(6)
    ]
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await asyncio.sleep(0)
    gate.set()
    results = await asyncio.gather(*tasks)
    assert client.calls == 1
    assert all(info == auto_delete.AutoDeleteInfo("active", 120) for info in results)


# ── Mode selection rules ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_timer_rules_select_mode_with_safe_fallback(monkeypatch):
    for period in (1, 30, 3600, 86400, 604800, 315360000):
        auto_delete.reset_cache_for_tests()
        info = await chat_modes.resolve_mode(
            CHAT, client=_TimerClient(period),
        )
        assert info["mode"] == "edit", period
        assert info["source"] == "auto_timer"
        assert info["timer_state"] == "active"

    auto_delete.reset_cache_for_tests()
    info = await chat_modes.resolve_mode(CHAT, client=_TimerClient(0))
    assert info["mode"] == "replace"
    assert info["source"] == "auto_timer"
    assert info["timer_state"] == "disabled"

    auto_delete.reset_cache_for_tests()
    info = await chat_modes.resolve_mode(
        CHAT, client=_TimerClient(fail=RuntimeError("telegram unavailable")),
    )
    assert info["mode"] == "edit"
    assert info["source"] == "auto_fallback"
    assert info["timer_state"] == "unknown"

    async def boom(*_args, **_kwargs):
        raise RuntimeError("timer layer exploded")

    monkeypatch.setattr(auto_delete, "get_chat_auto_delete", boom)
    info = await chat_modes.resolve_mode(CHAT, client=_TimerClient(60))
    assert info["mode"] == "edit"
    assert info["timer_state"] == "unknown"


@pytest.mark.asyncio
async def test_timer_detection_failure_does_not_interrupt_ai(monkeypatch, _state):
    async def boom(*_args, **_kwargs):
        raise RuntimeError("timer detection failed")

    monkeypatch.setattr(auto_delete, "get_chat_auto_delete", boom)
    helper = _HelperClient(_state.events)
    client = _TimerClient(604800, events=_state.events)
    event, client, _engine = await _run_ai(
        monkeypatch, _web_result("Answer despite timer failure"),
        helper=helper, client=client,
    )
    assert any("Answer despite timer failure" in str(text) for text in event.edits)
    assert client.deleted == []
    assert len(helper.sent) == 1


@pytest.mark.asyncio
async def test_active_long_timer_uses_default_edit_and_caches_rpc(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _TimerClient(604800, events=_state.events)
    event, _client, _engine = await _run_ai(
        monkeypatch, _web_result("Long timer edit answer"),
        helper=helper, client=client,
    )
    assert client.calls == 1
    assert client.deleted == []
    assert any("Long timer edit answer" in str(text) for text in event.edits)
    assert len(helper.sent) == 1

    event2, _client2, _engine2 = await _run_ai(
        monkeypatch, _web_result("Second long timer answer"),
        helper=helper, client=client,
    )
    assert client.calls == 1, "cached timer lookup must avoid a second RPC"
    assert client.deleted == []
    assert any("Second long timer answer" in str(text) for text in event2.edits)


@pytest.mark.asyncio
async def test_disabled_timer_uses_replace_inline_flow(monkeypatch, _state):
    helper = _HelperClient(_state.events)
    client = _TimerClient(0, events=_state.events)
    event, client, _engine = await _run_ai(
        monkeypatch, _web_result("Replace timer answer"),
        helper=helper, client=client,
    )
    assert client.deleted == [(CHAT, [MSG])]
    assert len(client.inline_sent) == 1
    assert helper.sent == [], "Replace must keep using the inline query/menu flow"
    assert helper.inline_edits
    final = helper.inline_edits[-1]
    assert final["message_id"] == client.inline_sent[0]["id"]
    assert "Replace timer answer" in final["text"]
    assert "Sources" not in final["text"]
    assert _button_urls(final["buttons"]) == []
    assert [len(row) for row in _button_rows(final["buttons"])] == [3, 2]
    assert not any("Replace timer answer" in str(text) for text in event.edits)
    assert event.replies == []


@pytest.mark.asyncio
async def test_obsolete_saved_values_ignored_and_unrelated_settings_survive(
    monkeypatch, _state,
):
    legacy = json.dumps({
        "schema_version": 1,
        "default": "hybrid",
        "chats": {str(CHAT): {"mode": "hybrid", "title": "Old"}},
    })
    _state.docs[chat_modes.DOCUMENT_KEY] = legacy
    _state.docs["unrelated:setting"] = "keep-me"
    loaded = await chat_modes.load()
    assert loaded["default"] == "edit"
    assert loaded["chats"] == {}
    assert chat_modes.is_obsolete_mode("hybrid") is True
    assert chat_modes.normalize_mode("hybrid") == ""

    helper = _HelperClient(_state.events)
    client = _TimerClient(0, events=_state.events)
    event, client, _engine = await _run_ai(
        monkeypatch, _web_result("After obsolete setting"),
        helper=helper, client=client,
    )
    assert client.deleted == [(CHAT, [MSG])]
    assert len(client.inline_sent) == 1
    assert helper.sent == []
    assert _state.docs[chat_modes.DOCUMENT_KEY] == legacy
    assert _state.docs["unrelated:setting"] == "keep-me"
    assert not any("After obsolete setting" in str(text) for text in event.edits)


# ── Capability-based buttons ────────────────────────────────────────────────


def test_capabilities_cover_normal_chat_search_and_tools():
    # Normal AI chat (no tools): no fake Sources/Continue Search buttons.
    caps, rows = _rows_for(EngineResult(success=True, response="Plain chat"))
    assert caps == {
        "sources": False,
        "continue_search": False,
        "answer_is_wrong": True,
        "chat_mode": True,
        "dismiss": True,
    }
    assert [len(row) for row in _button_rows(rows)] == [1, 2]
    assert all("Answer Is Wrong" in label for label in _button_rows(rows)[0])
    assert all(
        any(name in label for label in _button_rows(rows)[1])
        for name in ("Chat mode", "Dismiss")
    )
    assert _button_data(rows) == [
        f"action:ai_reply_wrong:{RID}",
        f"action:ai_reply_view:{RID}:modes",
        f"action:ai_reply_close:{RID}",
    ]

    # AI search: real sources + continuation + correction.
    caps, rows = _rows_for(_tool_result("web_search", response="Search answer"))
    assert caps == {
        "sources": True,
        "continue_search": True,
        "answer_is_wrong": True,
        "chat_mode": True,
        "dismiss": True,
    }
    assert [len(row) for row in _button_rows(rows)] == [3, 2]
    flat = " ".join(_button_texts(rows))
    for name in (
        "Sources", "Continue Search", "Answer Is Wrong",
        "Chat mode", "Dismiss",
    ):
        assert name in flat
    assert _button_data(rows) == [
        f"action:ai_reply_sources:{RID}:0",
        f"action:ai_reply_continue:{RID}",
        f"action:ai_reply_wrong:{RID}",
        f"action:ai_reply_view:{RID}:modes",
        f"action:ai_reply_close:{RID}",
    ]

    # Read-only non-web tool: correction is safe, search continuation is not.
    caps, rows = _rows_for(_tool_result("search", response="Saved search"))
    assert caps["sources"] is False
    assert caps["continue_search"] is False
    assert caps["answer_is_wrong"] is True
    assert [len(row) for row in _button_rows(rows)] == [1, 2]
    assert _button_data(rows) == [
        f"action:ai_reply_wrong:{RID}",
        f"action:ai_reply_view:{RID}:modes",
        f"action:ai_reply_close:{RID}",
    ]

    # Mutating tool: Answer Is Wrong must not invite a duplicate side effect.
    for mutating in ("save", "memory_store", "send_message"):
        caps, rows = _rows_for(_tool_result(mutating, response="Done"))
        assert caps["sources"] is False
        assert caps["continue_search"] is False
        assert caps["answer_is_wrong"] is False
        assert caps["chat_mode"] is True and caps["dismiss"] is True
        assert [len(row) for row in _button_rows(rows)] == [2]
        assert _button_data(rows) == [
            f"action:ai_reply_view:{RID}:modes",
            f"action:ai_reply_close:{RID}",
        ]

    # Confirmation-required / unknown tools are treated as non-retryable.
    for risky in ("cited_summary", "archive_evidence", "some_future_tool"):
        caps, _rows = _rows_for(_tool_result(risky, response="Result"))
        assert caps["answer_is_wrong"] is False
        assert caps["sources"] is False

    # Search + mutating: search controls stay, correction is hidden.
    caps, rows = _rows_for(_tool_result("web_search", "save", response="Saved"))
    assert caps["sources"] is True
    assert caps["continue_search"] is True
    assert caps["answer_is_wrong"] is False
    assert [len(row) for row in _button_rows(rows)] == [2, 2]
    flat = " ".join(_button_texts(rows))
    assert "Sources" in flat and "Continue Search" in flat
    assert "Answer Is Wrong" not in flat
    assert _button_data(rows) == [
        f"action:ai_reply_sources:{RID}:0",
        f"action:ai_reply_continue:{RID}",
        f"action:ai_reply_view:{RID}:modes",
        f"action:ai_reply_close:{RID}",
    ]

    # Explicit real sources without tool metadata still enable sources/search.
    explicit = [
        {"title": "Explicit", "url": "https://explicit.example/a"},
    ]
    caps, rows = _rows_for(
        EngineResult(success=True, response="Answer"), sources=explicit,
    )
    assert caps["sources"] is True
    assert caps["continue_search"] is True
    assert caps["answer_is_wrong"] is True
    assert [len(row) for row in _button_rows(rows)] == [3, 2]
    assert _button_urls(rows) == []
    assert any("Sources" in label for label in _button_texts(rows))


@pytest.mark.asyncio
async def test_replace_no_tool_answer_hides_sources_and_continue(
    monkeypatch, _state,
):
    helper = _HelperClient(_state.events)
    client = _RecordingSelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    assert handle is not None
    # Optimistic placeholder stays compact 3+2 while working.
    assert [len(row) for row in _button_rows(client.inline_sent[0]["buttons"])] == [3, 2]
    result = EngineResult(success=True, response="Plain answer")
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text="Plain answer",
        result=result, event=_Event(), client=client,
    )
    assert delivery.success is True
    final = helper.inline_edits[-1]
    assert "Plain answer" in final["text"]
    assert _button_data(final["buttons"]) == [
        f"action:ai_reply_wrong:{handle.request_id}",
        f"action:ai_reply_view:{handle.request_id}:modes",
        f"action:ai_reply_close:{handle.request_id}",
    ]
    assert [len(row) for row in _button_rows(final["buttons"])] == [1, 2]
    assert _button_data(final["buttons"]) == [
        f"action:ai_reply_wrong:{handle.request_id}",
        f"action:ai_reply_view:{handle.request_id}:modes",
        f"action:ai_reply_close:{handle.request_id}",
    ]


@pytest.mark.asyncio
async def test_replace_mutating_tool_hides_answer_is_wrong(monkeypatch, _state):
    helper = _HelperClient(_state.events)
    client = _RecordingSelfClient(_state.events)
    _install_helper(monkeypatch, helper)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=_Event(), client=client,
    )
    result = _tool_result("save", response="Saved the item")
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text="Saved the item",
        result=result, event=_Event(), client=client,
    )
    assert delivery.success is True
    final = helper.inline_edits[-1]
    assert _button_data(final["buttons"]) == [
        f"action:ai_reply_view:{handle.request_id}:modes",
        f"action:ai_reply_close:{handle.request_id}",
    ]
    assert [len(row) for row in _button_rows(final["buttons"])] == [2]
    assert _button_data(final["buttons"]) == [
        f"action:ai_reply_view:{handle.request_id}:modes",
        f"action:ai_reply_close:{handle.request_id}",
    ]


# ── Default/Edit companion interactions ─────────────────────────────────────


async def _completed_edit(monkeypatch, _state, result=None):
    helper = _HelperClient(_state.events)
    client = _TimerClient(604800, events=_state.events)
    event, client, _engine = await _run_ai(
        monkeypatch, result or _web_result("Companion answer"),
        helper=helper, client=client,
    )
    record = _last_interaction_record(_state)
    companion_id = record["final_message_id"]
    assert helper.sent
    assert companion_id == helper.sent[0]["id"]
    return record, helper, client, event, companion_id


def _callback_event(companion_id: int) -> _Event:
    event = _Event(chat_id=CHAT, message_id=companion_id)
    event.message_id = companion_id
    event.query = SimpleNamespace(msg_id=companion_id)
    return event


@pytest.mark.asyncio
async def test_edit_companion_callbacks_require_exact_binding(monkeypatch, _state):
    record, helper, client, _event, companion_id = await _completed_edit(
        monkeypatch, _state, _web_result("Protected answer"),
    )
    rid = record["id"]
    assert companion_id != MSG
    assert record["mode"] == "edit"
    assert record["answer_message_id"] == MSG

    assert await chat_interaction.edit_reply_view(rid, OTHER_CHAT, companion_id, "modes") is False
    assert await chat_interaction.continue_reply_search(rid, OTHER_CHAT, companion_id) is False
    assert await chat_interaction.mark_reply_wrong(rid, OTHER_CHAT, companion_id) is False
    assert (await chat_interaction.close_reply_request(rid, OTHER_CHAT, companion_id))[0] is False

    # The owner's request/answer message id is never a callback target.
    assert await chat_interaction.edit_reply_view(rid, CHAT, MSG, "modes") is False
    assert await chat_interaction.continue_reply_search(rid, CHAT, MSG) is False
    assert await chat_interaction.mark_reply_wrong(rid, CHAT, MSG) is False
    assert (await chat_interaction.close_reply_request(rid, CHAT, MSG))[0] is False
    # An unrelated Helper message id in the same chat is rejected too.
    assert (await chat_interaction.close_reply_request(rid, CHAT, companion_id + 1))[0] is False

    old_owner = inline_engine.get_owner_id()
    inline_engine.set_owner_id(OWNER + 1)
    try:
        assert (await chat_interaction.close_reply_request(rid, CHAT, companion_id))[0] is False
        assert await chat_interaction.edit_reply_view(rid, CHAT, companion_id, "modes") is False
    finally:
        inline_engine.set_owner_id(old_owner)
    assert helper.deleted == []
    assert helper.edits == []
    assert client.edits == []


@pytest.mark.asyncio
async def test_edit_modes_view_is_automatic_and_read_only(monkeypatch, _state):
    record, helper, client, _event, companion_id = await _completed_edit(monkeypatch, _state)
    rid = record["id"]
    callback = _callback_event(companion_id)
    writes_before = len(_state.writes)
    await ai_chat_mode._ai_reply_view_action(callback, f"{rid}:modes", CHAT)
    assert callback.edits
    text = str(callback.edits[-1])
    assert "Chat interaction mode" in text
    assert "Auto-delete timer: Active (604800s)" in text
    assert "Effective: Default/Edit" in text
    assert "Hybrid" not in text
    datas = _button_data(callback.edit_calls[-1]["buttons"])
    assert f"action:ai_reply_view:{rid}:answer" in datas
    assert not any("set_mode" in item for item in datas)
    assert len(_state.writes) == writes_before
    assert helper.edits == []
    assert client.edits == []


@pytest.mark.asyncio
async def test_edit_followup_edits_owner_answer_and_keeps_companion(monkeypatch, _state):
    record, helper, client, _event, companion_id = await _completed_edit(monkeypatch, _state)
    rid = record["id"]
    followup = _tool_result("web_search", response="Expanded answer with new source")
    followup.metadata["tool_results"][0]["data"]["results"] = [
        {"title": "New Source", "url": "https://new.example/x"},
    ]
    engine = _FollowupEngine([followup])
    callback = _callback_event(companion_id)
    ok = await chat_interaction.continue_reply_search(
        rid, CHAT, companion_id, event=callback, engine=engine,
    )
    assert ok is True
    assert engine.calls == 1
    assert client.deleted == []
    assert helper.edits == [], "companion keyboard stays untouched by answer edits"
    assert helper.inline_edits == []
    # Progress + final edits target the owner's own answer message.
    assert client.edits
    for edit in client.edits:
        assert edit["chat_id"] == CHAT
        assert edit["message_id"] == MSG
    final = client.edits[-1]
    assert "Expanded answer with new source" in final["text"]
    assert "Sources" in final["text"]
    assert "Source A" in final["text"]
    assert "New Source" in final["text"]
    assert "https://new.example/x" not in final["text"]
    assert final["link_preview"] is False
    urls = [
        getattr(entity, "url", "")
        for entity in (final["formatting_entities"] or ())
    ]
    assert "https://example.com/a" in urls
    assert "https://new.example/x" in urls
    updated = await chat_interaction.get_request(rid)
    assert updated["capabilities"]["sources"] is True
    assert updated["capabilities"]["continue_search"] is True
    assert updated["capabilities"]["answer_is_wrong"] is True
    assert "https://new.example/x" in [item["url"] for item in updated["sources"]]
    assert any(
        "Searching" in str(edit.get("text", "")) for edit in client.edits[:-1]
    )
    # The companion answer view still renders the stored answer panel content.
    view_text, rows = chat_interaction.reply_answer_text(updated), chat_interaction.reply_answer_rows(updated)
    assert "Answer delivered above." in view_text
    assert any("Sources" in label for label in _button_texts(rows))


@pytest.mark.asyncio
async def test_edit_followup_denied_for_unsupported_tool_capabilities(
    monkeypatch, _state,
):
    result = _tool_result("save", response="Saved the item")
    record, helper, client, _event, companion_id = await _completed_edit(
        monkeypatch, _state, result,
    )
    rid = record["id"]
    assert record["capabilities"]["answer_is_wrong"] is False
    assert record["capabilities"]["continue_search"] is False
    engine = _FollowupEngine([_web_result("Must not run")])
    _install_followup_engine(monkeypatch, engine)
    callback = _callback_event(companion_id)
    assert await chat_interaction.mark_reply_wrong(
        rid, CHAT, companion_id, event=callback, engine=engine,
    ) is False
    assert await chat_interaction.continue_reply_search(
        rid, CHAT, companion_id, event=callback, engine=engine,
    ) is False
    assert engine.calls == 0
    assert client.edits == []
    assert helper.edits == [] and helper.inline_edits == []
    assert callback.edits == []
    unchanged = await chat_interaction.get_request(rid)
    assert unchanged["status"] == "completed"


@pytest.mark.asyncio
async def test_edit_duplicate_followup_runs_only_once(monkeypatch, _state):
    record, helper, client, _event, companion_id = await _completed_edit(monkeypatch, _state)
    rid = record["id"]
    hold = asyncio.Event()
    engine = _FollowupEngine([_web_result("Single edit followup")], hold=hold)
    _install_followup_engine(monkeypatch, engine)
    callback = _callback_event(companion_id)
    first = await chat_interaction.continue_reply_search(
        rid, CHAT, companion_id, event=callback, engine=engine, background=True,
    )
    assert first is True
    await asyncio.wait_for(engine.started.wait(), timeout=1.0)
    second = await chat_interaction.continue_reply_search(
        rid, CHAT, companion_id, event=callback, engine=engine, background=True,
    )
    assert second is False
    hold.set()
    await _wait_followups(rid)
    assert engine.calls == 1
    assert helper.edits == [] and helper.inline_edits == []
    assert "Single edit followup" in client.edits[-1]["text"]


@pytest.mark.asyncio
async def test_edit_answer_is_wrong_followup_edits_answer_with_sources(
    monkeypatch, _state,
):
    record, helper, client, _event, companion_id = await _completed_edit(monkeypatch, _state)
    rid = record["id"]
    engine = _FollowupEngine([_web_result("Corrected answer")])
    callback = _callback_event(companion_id)
    ok = await chat_interaction.mark_reply_wrong(
        rid, CHAT, companion_id, event=callback, engine=engine,
    )
    assert ok is True
    assert engine.calls == 1
    assert "previous answer" in engine.requests[0].user_message.lower()
    assert client.edits[-1]["message_id"] == MSG
    assert "Corrected answer" in client.edits[-1]["text"]
    assert "Sources" in client.edits[-1]["text"]
    assert helper.edits == [] and helper.inline_edits == []


@pytest.mark.asyncio
async def test_edit_dismiss_deletes_only_helper_companion(monkeypatch, _state):
    record, helper, client, _event, companion_id = await _completed_edit(monkeypatch, _state)
    rid = record["id"]
    callback = _callback_event(companion_id)
    await ai_chat_mode._ai_reply_close_action(callback, f"{rid}:", CHAT)
    assert helper.deleted == [(CHAT, [companion_id])]
    assert client.deleted == [], "the answer message must be preserved"
    assert lifecycle_mod.get_lifecycle().sessions.get(CHAT, companion_id) is None
    closed = await chat_interaction.get_request(rid)
    assert closed["closed"] is True and closed["status"] == "closed"
    # Idempotent dismiss sends no second delete.
    await ai_chat_mode._ai_reply_close_action(callback, f"{rid}:", CHAT)
    assert len(helper.deleted) == 1
    assert await chat_interaction.edit_reply_view(rid, CHAT, companion_id, "answer") is False
    # Wrong chat never dismisses the companion.
    record2, helper2, _client2, _event2, companion2 = await _completed_edit(monkeypatch, _state)
    await ai_chat_mode._ai_reply_close_action(
        _callback_event(companion2), f"{record2['id']}:", OTHER_CHAT,
    )
    assert helper2.deleted == []


@pytest.mark.asyncio
async def test_edit_delivery_has_no_duplicate_answer_or_companion(monkeypatch, _state):
    helper = _HelperClient(_state.events)
    client = _TimerClient(604800, events=_state.events)
    event, client, _engine = await _run_ai(
        monkeypatch, _web_result("One logical answer"),
        helper=helper, client=client,
    )
    answer_edits = [
        text for text in event.edits if "One logical answer" in str(text)
    ]
    assert len(answer_edits) == 1
    assert event.replies == []
    assert len(helper.sent) == 1
    assert helper.edits == []
    assert client.deleted == []
    assert client.edits == []
    assert len(client.inline_sent) == 0
