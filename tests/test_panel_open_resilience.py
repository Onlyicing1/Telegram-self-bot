"""Panel-opening resilience and bounded fallback regressions.

These tests exercise the real Menu handler, inline engine, panel lifecycle,
callback admission gate and Helper Bot health check through fake Telegram ends.
No live Telegram, Supabase or provider is contacted.
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest
from telethon import events

from backend.helper import (
    callback_gate,
    client as helper_client_mod,
    inline_engine,
    inline_sender,
    lifecycle as lifecycle_mod,
    panels,
)
from backend.helper.lifecycle import PanelLifecycleManager, PanelState
from backend.helper.panel_render import render
from backend.bot.handlers import misc
from backend.runtime import heartbeat
from backend.runtime.supervisor import RuntimeSupervisor
from backend.services import appearance_service, settings_service

OWNER = 910001
CHAT_A = -100910001
CHAT_B = -100910002
MSG = 9101
OTHER_MSG = 9102


class _MenuEvent:
    def __init__(self, chat_id: int = CHAT_A):
        self.raw_text = "Menu"
        self.chat_id = chat_id
        self.sender_id = OWNER
        self.message = SimpleNamespace(id=55)
        self.actions: list[str] = []
        self.edits: list[tuple[str, dict]] = []

    async def delete(self):
        self.actions.append("delete")

    async def edit(self, text, **kwargs):
        self.actions.append("edit")
        self.edits.append((text, kwargs))
        return True


def _capture_menu_handler() -> callable:
    captured: dict = {}

    class _Client:
        def on(self, *_args, **_kwargs):
            def _decorator(fn):
                captured["menu"] = fn
                return fn

            return _decorator

    misc.register(_Client(), OWNER)
    return captured["menu"]


def _fake_helper(connected: bool = True):
    return SimpleNamespace(is_connected=lambda: bool(connected))


@pytest.mark.asyncio
async def test_menu_opens_inline_panel_when_both_clients_are_healthy(monkeypatch):
    manager = lifecycle_mod.get_lifecycle()
    manager.sessions.clear_all()
    manager.timers.stop_all()

    class _Result:
        def __init__(self):
            self.clicked: list[int] = []

        async def click(self, chat_id):
            self.clicked.append(chat_id)
            return SimpleNamespace(
                id=701, chat_id=chat_id, inline_message_id=""
            )

    result = _Result()

    class _Self:
        def __init__(self):
            self.queries: list[tuple] = []

        async def inline_query(self, username, query, entity=None):
            self.queries.append((username, query, entity))
            return [result]

    self_client = _Self()
    manager.configure(self_client, OWNER)
    monkeypatch.setattr(settings_service, "is_reuse_existing_panel", lambda: False)
    monkeypatch.setattr(settings_service, "is_auto_close_enabled", lambda: False)
    monkeypatch.setattr(helper_client_mod, "is_available", lambda: True)
    monkeypatch.setattr(inline_engine, "_helper_username", "TestHelperBot")
    monkeypatch.setattr(misc, "get_client", lambda: _fake_helper(True))
    monkeypatch.setattr(appearance_service, "claim_built", lambda panel_id: None)

    handler = _capture_menu_handler()
    event = _MenuEvent()
    await asyncio.wait_for(handler(event), timeout=1.0)

    assert self_client.queries == [("TestHelperBot", "menu", CHAT_A)]
    assert result.clicked == [CHAT_A]
    assert manager.sessions.get(CHAT_A, 701) is not None
    assert event.actions == ["delete"]
    assert event.edits == []

    manager.sessions.clear_all()
    manager.timers.stop_all()


@pytest.mark.asyncio
async def test_menu_falls_back_to_text_when_inline_query_fails(monkeypatch):
    async def _failed_panel(self_client, chat_id, query):
        return False

    monkeypatch.setattr(misc, "get_client", lambda: _fake_helper(True))
    monkeypatch.setattr(misc, "send_inline_panel", _failed_panel)
    handler = _capture_menu_handler()
    event = _MenuEvent()

    await asyncio.wait_for(handler(event), timeout=1.0)

    assert "delete" not in event.actions  # the trigger was not deleted first
    assert event.edits
    text = event.edits[-1][0]
    assert "Choose a category:" in text
    assert "Helper panel could not be opened" in text
    assert "Helper inline query failed" in text


@pytest.mark.asyncio
async def test_menu_falls_back_immediately_when_helper_is_disconnected(monkeypatch):
    calls = 0

    async def _must_not_call(self_client, chat_id, query):
        nonlocal calls
        calls += 1
        return True

    monkeypatch.setattr(misc, "get_client", lambda: _fake_helper(False))
    monkeypatch.setattr(misc, "send_inline_panel", _must_not_call)
    handler = _capture_menu_handler()
    event = _MenuEvent()

    await asyncio.wait_for(handler(event), timeout=1.0)

    assert calls == 0
    assert "delete" not in event.actions
    assert event.edits
    assert "Helper Bot unavailable" in event.edits[-1][0]
    assert "Choose a category:" in event.edits[-1][0]


@pytest.mark.asyncio
async def test_inline_query_and_click_timeouts_are_bounded_and_reported(monkeypatch):
    class _HangingSelf:
        async def inline_query(self, *_args, **_kwargs):
            await asyncio.sleep(5)

    class _HangingResult:
        async def click(self, _chat_id):
            await asyncio.sleep(5)

    monkeypatch.setattr(inline_engine, "_helper_username", "TestHelperBot")
    monkeypatch.setattr(inline_engine, "INLINE_QUERY_TIMEOUT_S", 0.05)
    monkeypatch.setattr(inline_engine, "INLINE_CLICK_TIMEOUT_S", 0.05)

    started = time.monotonic()
    results, reason = await inline_engine.query_results(
        _HangingSelf(), CHAT_A, "menu"
    )
    assert results is None
    assert "timed out" in reason
    assert time.monotonic() - started < 0.5

    started = time.monotonic()
    msg, reason = await inline_engine.click_result(
        _HangingSelf(), CHAT_A, _HangingResult()
    )
    assert msg is None
    assert "timed out" in reason
    assert time.monotonic() - started < 0.5


@pytest.mark.asyncio
async def test_send_inline_panel_refuses_disconnected_helper_without_waiting(monkeypatch):
    async def _must_not_trigger(*_args, **_kwargs):
        raise AssertionError("inline trigger must not run for a disconnected helper")

    monkeypatch.setattr(helper_client_mod, "is_available", lambda: False)
    monkeypatch.setattr(inline_engine, "trigger", _must_not_trigger)

    started = time.monotonic()
    ok = await asyncio.wait_for(
        inline_sender.send_inline_panel(None, CHAT_A, "menu"), timeout=0.5
    )
    assert ok is False
    assert time.monotonic() - started < 0.2


@pytest.mark.asyncio
async def test_helper_inline_router_answers_while_video_delivery_is_pending(
    monkeypatch,
):
    def _preview_without_media(panel_id, extra, title, body):
        return title, body

    async def _delivery_ready(force=False):
        return True

    async def _must_not_prepare(*_args, **_kwargs):
        raise AssertionError("inline query must not wait for video preparation")

    monkeypatch.setattr(appearance_service, "is_eligible", lambda panel_id: True)
    monkeypatch.setattr(appearance_service, "with_preview", _preview_without_media)
    monkeypatch.setattr(appearance_service, "delivery_ready", _delivery_ready)
    monkeypatch.setattr(appearance_service, "preview_active", lambda: True)
    monkeypatch.setattr(appearance_service, "preview_version", lambda: "vd910001")
    monkeypatch.setattr(appearance_service, "selected_media_kind", lambda: "video")
    monkeypatch.setattr(
        appearance_service, "video_delivery_blocked", lambda version=None: False
    )
    monkeypatch.setattr(
        appearance_service, "cached_video_document", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        appearance_service, "ensure_video_document", _must_not_prepare
    )
    monkeypatch.setattr(inline_engine, "is_owner", lambda event, owner: True)

    async def _builder(event, extra):
        return [render("LifeOS", "Choose a category:", [])]

    monkeypatch.setitem(inline_engine._builders, "menu", _builder)

    class _Helper:
        def __init__(self):
            self.handlers: list = []

        def on(self, _event):
            def _decorator(fn):
                self.handlers.append(fn)
                return fn

            return _decorator

    helper = _Helper()
    inline_engine.register_inline_handler(helper, OWNER)
    router = next(fn for fn in helper.handlers if fn.__name__ == "_inline_router")

    class _InlineEvent:
        text = "menu"
        sender_id = OWNER

        def __init__(self):
            self.answers: list = []

        async def answer(self, results=None, **_kwargs):
            self.answers.append(results)

    event = _InlineEvent()
    started = time.monotonic()
    await asyncio.wait_for(router(event), timeout=1.0)
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    assert len(event.answers) == 1
    result = event.answers[0][0]
    assert result.type == "article"
    message = result.send_message
    assert "LifeOS" in message.message
    assert "Choose a category:" in message.message
    assert "Video preview is not ready yet" in message.message
    assert message.no_webpage is True


@pytest.mark.asyncio
async def test_rejected_media_result_still_sends_the_text_fallback(monkeypatch):
    class _RejectedPhotoError(Exception):
        pass

    _RejectedPhotoError.__name__ = "PhotoThumbUrlEmptyError"

    async def _media_result(panel_id, extra, built, *, allow_video_prepare=True):
        return [
            SimpleNamespace(
                type="photo",
                id="photo:v:0",
                title="LifeOS",
                send_message=SimpleNamespace(reply_markup=None, entities=None),
            )
        ]

    monkeypatch.setattr(
        appearance_service, "apply_to_inline_results", _media_result
    )
    monkeypatch.setattr(
        appearance_service, "contains_media_result", lambda results: True
    )
    monkeypatch.setattr(inline_engine, "is_owner", lambda event, owner: True)

    async def _builder(event, extra):
        return [render("LifeOS", "Choose a category:", [])]

    monkeypatch.setitem(inline_engine._builders, "menu", _builder)

    class _Helper:
        def __init__(self):
            self.handlers: list = []

        def on(self, _event):
            def _decorator(fn):
                self.handlers.append(fn)
                return fn

            return _decorator

    helper = _Helper()
    inline_engine.register_inline_handler(helper, OWNER)
    router = next(fn for fn in helper.handlers if fn.__name__ == "_inline_router")

    class _TelethonLikeInlineEvent:
        text = "menu"
        sender_id = OWNER

        def __init__(self):
            self._answered = False
            self.sent: list = []

        async def answer(self, results=None, **_kwargs):
            if self._answered:
                return
            self._answered = True
            if results and getattr(results[0], "type", "") == "photo":
                raise _RejectedPhotoError("thumbnail missing")
            self.sent.append(results)

    event = _TelethonLikeInlineEvent()
    await asyncio.wait_for(router(event), timeout=1.0)

    assert len(event.sent) == 1
    fallback = event.sent[0][0]
    assert fallback.type == "article"
    assert "Choose a category:" in fallback.send_message.message
    assert fallback.send_message.no_webpage is True


@pytest.mark.asyncio
async def test_callback_ack_timeout_does_not_freeze_the_click(monkeypatch):
    callback_gate.reset()
    manager = lifecycle_mod.get_lifecycle()
    manager.sessions.clear_all()
    manager.timers.stop_all()
    monkeypatch.setattr(callback_gate, "ACK_TIMEOUT_S", 0.05)

    async def _panel(event, extra):
        return "Resilient Panel", f"view:{extra}", []

    panels.register_panel("_resilient_panel", _panel)
    manager.sessions.create(CHAT_A, MSG, "_resilient_panel")

    captured: dict = {}

    class _HelperClient:
        def on(self, builder):
            def _decorator(fn):
                if isinstance(builder, events.CallbackQuery):
                    captured.setdefault("router", fn)
                return fn

            return _decorator

    panels.register_callback_handlers(_HelperClient(), OWNER)
    router = captured["router"]

    class _SlowAckClick:
        data = b"panel:_resilient_panel:slow"
        sender_id = OWNER
        chat_id = CHAT_A
        message_id = MSG
        inline_message_id = None

        def __init__(self):
            self.query = SimpleNamespace(query_id=910001, msg_id=MSG)
            self.answer_count = 0
            self.edits: list[str] = []

        async def answer(self, *_args, **_kwargs):
            self.answer_count += 1
            await asyncio.sleep(5)

        async def edit(self, text, **_kwargs):
            self.edits.append(text)

    click = _SlowAckClick()
    started = time.monotonic()
    await asyncio.wait_for(router(click), timeout=1.0)
    elapsed = time.monotonic() - started

    assert elapsed < 0.5
    assert click.answer_count == 1
    assert click.edits and "view:slow" in click.edits[-1]
    record = callback_gate.recent_timings()[-1]
    assert record.outcome == "completed"
    assert "TimeoutError" in record.ack_error

    callback_gate.reset()
    manager.sessions.clear_all()
    manager.timers.stop_all()


@pytest.mark.asyncio
async def test_a_blocked_panel_create_does_not_block_another_chat(monkeypatch):
    monkeypatch.setattr(settings_service, "is_auto_close_enabled", lambda: False)
    started = asyncio.Event()
    release = asyncio.Event()

    async def _trigger(self_client, chat_id, query):
        if chat_id == CHAT_A:
            started.set()
            await release.wait()
            return True, chat_id, 91011, ""
        return True, chat_id, 91012, ""

    monkeypatch.setattr(inline_engine, "trigger", _trigger)
    manager = PanelLifecycleManager()
    manager.configure(SimpleNamespace(), OWNER)

    blocked = asyncio.create_task(manager.create_panel(CHAT_A, "menu"))
    await asyncio.wait_for(started.wait(), timeout=1.0)

    ok, chat_id, msg_id = await asyncio.wait_for(
        manager.create_panel(CHAT_B, "menu"), timeout=0.5
    )
    assert ok is True
    assert chat_id == CHAT_B and msg_id == 91012
    assert manager.sessions.get(CHAT_B, 91012) is not None

    release.set()
    ok_a, _chat_a, msg_a = await asyncio.wait_for(blocked, timeout=1.0)
    assert ok_a is True and msg_a == 91011


@pytest.mark.asyncio
async def test_create_panel_timeout_returns_false_and_clears_creating_state(
    monkeypatch,
):
    monkeypatch.setattr(settings_service, "is_auto_close_enabled", lambda: False)
    monkeypatch.setattr(lifecycle_mod, "_PANEL_CREATE_TIMEOUT_S", 0.05)

    async def _hang(self_client, chat_id, query):
        await asyncio.sleep(5)

    monkeypatch.setattr(inline_engine, "trigger", _hang)
    manager = PanelLifecycleManager()
    manager.configure(SimpleNamespace(), OWNER)

    started = time.monotonic()
    ok, chat_id, msg_id = await manager.create_panel(CHAT_A, "menu")
    assert ok is False
    assert chat_id == CHAT_A and msg_id == 0
    assert time.monotonic() - started < 0.5
    assert manager.get_state(CHAT_A, 0) is PanelState.IDLE
    assert manager.sessions.find_all_by_chat(CHAT_A) == []


@pytest.mark.asyncio
async def test_blocked_callback_on_one_panel_does_not_block_another_panel(monkeypatch):
    callback_gate.reset()
    manager = lifecycle_mod.get_lifecycle()
    manager.sessions.clear_all()
    manager.timers.stop_all()

    entered = asyncio.Event()
    release = asyncio.Event()

    async def _panel(event, extra):
        if extra == "blocked":
            entered.set()
            await release.wait()
        return "Independent Panel", f"view:{extra}", []

    panels.register_panel("_independent_panel", _panel)
    manager.sessions.create(CHAT_A, MSG, "_independent_panel")
    manager.sessions.create(CHAT_A, OTHER_MSG, "_independent_panel")

    captured: dict = {}

    class _HelperClient:
        def on(self, builder):
            def _decorator(fn):
                if isinstance(builder, events.CallbackQuery):
                    captured.setdefault("router", fn)
                return fn

            return _decorator

    panels.register_callback_handlers(_HelperClient(), OWNER)
    router = captured["router"]

    class _Click:
        def __init__(self, data: str, query_id: int, msg_id: int):
            self.data = data.encode()
            self.sender_id = OWNER
            self.chat_id = CHAT_A
            self.message_id = msg_id
            self.inline_message_id = None
            self.query = SimpleNamespace(query_id=query_id, msg_id=msg_id)
            self.edits: list[str] = []

        async def answer(self, *_args, **_kwargs):
            return True

        async def edit(self, text, **_kwargs):
            self.edits.append(text)

    first = asyncio.create_task(
        router(_Click("panel:_independent_panel:blocked", 920001, MSG))
    )
    await asyncio.wait_for(entered.wait(), timeout=1.0)

    other = _Click("panel:_independent_panel:free", 920002, OTHER_MSG)
    await asyncio.wait_for(router(other), timeout=1.0)
    assert other.edits and "view:free" in other.edits[-1]

    release.set()
    await asyncio.wait_for(first, timeout=1.0)

    callback_gate.reset()
    manager.sessions.clear_all()
    manager.timers.stop_all()


@pytest.mark.asyncio
async def test_supervisor_detects_a_disconnected_helper_client():
    supervisor = RuntimeSupervisor(
        {
            "API_ID": 1,
            "API_HASH": "x",
            "SESSION_STRING": "x",
            "OWNER_ID": OWNER,
            "TZ": "UTC",
        }
    )
    supervisor.helper_enabled = True
    helper = SimpleNamespace(is_connected=lambda: True)
    supervisor.helper_client = helper
    supervisor._helper_task = asyncio.current_task()

    assert supervisor._helper_healthy() is True
    helper.is_connected = lambda: False
    assert supervisor._helper_healthy() is False
    supervisor.helper_client = None
    assert supervisor._helper_healthy() is False
    supervisor.helper_enabled = False
    assert supervisor._helper_healthy() is True


@pytest.mark.asyncio
async def test_heartbeat_marks_dead_helper_and_triggers_recovery(monkeypatch):
    reconnects = 0

    class _Supervisor:
        helper_enabled = True
        _recovery_lock = asyncio.Lock()

        def _helper_healthy(self):
            return False

        async def _trigger_reconnect(self):
            nonlocal reconnects
            reconnects += 1

    saved_state = dict(heartbeat._state_ref)
    saved_supervisor = heartbeat._supervisor_ref
    monkeypatch.setattr(heartbeat, "_INTERVAL", 0.01)
    heartbeat._state_ref.update(
        runtime_state="READY",
        self_connected=True,
        helper_connected=True,
        _client_ref=None,
    )
    heartbeat.configure(_Supervisor())
    task = asyncio.create_task(heartbeat._heartbeat_loop())
    try:
        for _ in range(100):
            await asyncio.sleep(0.01)
            if reconnects:
                break
        assert reconnects >= 1
        assert heartbeat._state_ref["helper_connected"] is False
    finally:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
        heartbeat._state_ref.clear()
        heartbeat._state_ref.update(saved_state)
        heartbeat._supervisor_ref = saved_supervisor
