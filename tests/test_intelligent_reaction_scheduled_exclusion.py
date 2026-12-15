"""Scheduled-message exclusion on the batched Intelligent Reaction engine.

Pins the ported contract, offline:

* a message emitted for a claimed scheduled occurrence is recorded by the EXACT
  ``(chat_id, message_id)`` Telegram assigned it, from the trusted
  ``SCHEDULED_OCCURRENCE_EXTRA`` marker — never from task arguments or text;
* the engine refuses that pair BEFORE the dedup registry, settings, the
  probability draw, the catalog read, provider resolution, the coalescing queue,
  the AI request and the reaction send;
* a manually authored message with the same text or in the same chat is a
  different message id and stays eligible;
* a scheduled message never joins an in-flight batch, while normal messages
  still share one request.

Everything runs offline through the real tools, registry, executor and engine;
only the Telegram transport and the provider are fakes.
"""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.ai.task_contract import SCHEDULED_OCCURRENCE_EXTRA
from backend.ai.tools.context import ToolContext
from backend.services import intelligent_reaction_service as engine
from backend.services import reaction_service
from backend.services import reaction_source_service
from backend.services import scheduled_message_origin
from backend.services import settings_service

OWNER = 424242
CHAT = -1001234567890
TEXT = "⚽"
MSG = 555
CATALOG = ("👍", "❤", "🎉")


@pytest.fixture(autouse=True)
def _isolated_state():
    old_cache = dict(settings_service._cache)
    engine.reset_loop_guard()
    engine.reset_coalescer()
    scheduled_message_origin.reset_scheduled_sends()
    yield
    engine.reset_loop_guard()
    engine.reset_coalescer()
    scheduled_message_origin.reset_scheduled_sends()
    settings_service._cache.clear()
    settings_service._cache.update(old_cache)


def _run(coro):
    return asyncio.run(coro)


def _settings(monkeypatch, *, enabled=True, probability=100, auto=False):
    monkeypatch.setattr(settings_service, "is_intelligent_reaction_enabled", lambda: enabled)
    monkeypatch.setattr(settings_service, "intelligent_reaction_probability", lambda: probability)
    monkeypatch.setattr(settings_service, "is_auto_reaction_enabled", lambda: auto)


def _catalog(monkeypatch, emojis=CATALOG):
    calls: list = []

    async def fake(client):
        calls.append(client)
        return {
            "ok": True, "error": None, "detail": None, "cached": False,
            "options": [
                {"reaction": {"kind": "emoji", "emoji": e}, "emoji": e, "title": ""}
                for e in emojis
            ],
        }

    monkeypatch.setattr(reaction_source_service, "load_reactions", fake)
    return calls


def _send(monkeypatch):
    calls: list = []

    async def fake(client, owner_id, chat_id, msg_id, reaction):
        calls.append((client, owner_id, chat_id, msg_id, reaction))
        return {"ok": True, "reaction": reaction}

    monkeypatch.setattr(reaction_service, "react_to_message", fake)
    return calls


def _forbid_send(monkeypatch):
    async def boom(*args, **kwargs):
        raise AssertionError("no reaction may be sent")

    monkeypatch.setattr(reaction_service, "react_to_message", boom)


class FakeResponse:
    def __init__(self, text: str = "", success: bool = True):
        self.text = text
        self.success = success


class FakeManager:
    def __init__(self, text: str = '{"reaction": "👍"}'):
        self.text = text
        self.calls: list[dict] = []

    async def chat(self, messages, **kwargs):
        self.calls.append({"messages": messages, "kwargs": kwargs})
        return FakeResponse(self.text)


def _message(**overrides):
    message = {
        "id": MSG,
        "chat_id": CHAT,
        "sender_id": OWNER,
        "text": TEXT,
        "out": True,
        "reply_to_msg_id": None,
    }
    message.update(overrides)
    return message


def _process(manager=None, *, message=None, **kwargs):
    kwargs.setdefault("draw", lambda: 0.0)
    return _run(
        engine.process_outgoing_message(
            owner_id=kwargs.pop("owner_id", OWNER),
            client=kwargs.pop("client", object()),
            message=message if message is not None else _message(),
            manager=manager,
            **kwargs,
        )
    )


async def _submit(message, manager, *, draw: float = 0.0):
    return await engine.process_outgoing_message(
        owner_id=OWNER,
        client=object(),
        message=message,
        manager=manager,
        draw=lambda: draw,
    )


def _msg(msg_id: int, text: str = "hello", **overrides) -> dict:
    return _message(id=msg_id, text=text, **overrides)


def _batch_answer(count: int, reaction: str = "👍") -> str:
    return json.dumps({"results": [{"id": i, "reaction": reaction} for i in range(1, count + 1)]})


def _payload(messages) -> dict:
    return json.loads(messages[1]["content"])


def _prompt_count(messages) -> int:
    payload = _payload(messages)
    return len(payload["messages"]) if "messages" in payload else 1


async def _until(predicate, attempts: int = 10000) -> None:
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition was not reached")


class _GateManager:
    """ProviderManager fake whose calls block until the test releases them."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list = []
        self.in_flight = 0
        self.max_in_flight = 0
        self._gates: list = []
        self._changed = asyncio.Event()

    async def chat(self, messages, **kwargs):
        self.calls.append(messages)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        gate = asyncio.Event()
        self._gates.append(gate)
        self._changed.set()
        try:
            await gate.wait()
        finally:
            self.in_flight -= 1
        answer = self.answers.pop(0)
        return FakeResponse(answer if isinstance(answer, str) else json.dumps(answer))

    async def wait_for_call(self, count: int) -> None:
        while len(self.calls) < count:
            await self._changed.wait()
            self._changed.clear()

    def release(self, index: int) -> None:
        self._gates[index].set()


# ── the real send paths record exact identities ─────────────────────────────

def _telegram(*, message_id: int = MSG, chat_id: int = CHAT):
    telegram = MagicMock()
    telegram.send_message = AsyncMock(return_value={
        "id": message_id, "chat_id": chat_id, "text": TEXT, "out": True,
    })
    return telegram


async def _execute_tool(tool: str, telegram, *, scheduled: bool, arguments=None):
    from backend.ai.tools.executor import ToolExecutor
    from backend.ai.tools.registry import create_default_registry

    context_extra = {"chat_id": CHAT}
    if scheduled:
        context_extra[SCHEDULED_OCCURRENCE_EXTRA] = True
    ctx = ToolContext(telegram=telegram, owner_id=OWNER, tz_str="UTC", extra=context_extra)
    executor = ToolExecutor(create_default_registry(ctx), ctx)
    results = await executor.execute_calls(
        [{"name": tool, "arguments": arguments or {"text": TEXT}}],
        owner_id=OWNER,
    )
    return results[0]


def test_scheduled_send_is_recorded_by_exact_identity():
    telegram = _telegram()
    result = _run(_execute_tool("send_message", telegram, scheduled=True))
    assert result.success is True
    telegram.send_message.assert_awaited_once_with(CHAT, TEXT)
    assert scheduled_message_origin.is_scheduled_message(CHAT, MSG) is True
    assert scheduled_message_origin.is_scheduled_message(CHAT, MSG + 1) is False
    assert scheduled_message_origin.is_scheduled_message(OWNER, MSG) is False


def test_manual_send_records_nothing():
    result = _run(_execute_tool("send_message", _telegram(), scheduled=False))
    assert result.success is True
    assert scheduled_message_origin.is_scheduled_message(CHAT, MSG) is False


def test_scheduled_question_is_recorded():
    result = _run(_execute_tool(
        "ask_owner", _telegram(), scheduled=True, arguments={"question": "Continue?"},
    ))
    assert result.success is True
    assert scheduled_message_origin.is_scheduled_message(CHAT, MSG) is True


def test_scheduled_result_delivery_is_recorded():
    coordinator = object.__new__(engine_task_execution().TaskExecutionCoordinator)
    coordinator.owner_id = OWNER
    task = SimpleNamespace(
        id="task-1",
        notification_destination={"deliver_result": True, "chat_id": CHAT},
        actions=[],
    )
    ctx = ToolContext(telegram=_telegram(), owner_id=OWNER, tz_str="UTC", extra={})
    _run(coordinator._deliver_result(
        task, [SimpleNamespace(message="done")], ctx, "occurrence-1",
    ))
    assert scheduled_message_origin.is_scheduled_message(CHAT, MSG) is True


def engine_task_execution():
    from backend.ai import task_execution

    return task_execution


def test_a_task_argument_cannot_forge_the_marker():
    _run(_execute_tool(
        "send_message",
        _telegram(),
        scheduled=False,
        arguments={
            "text": TEXT,
            "scheduled_occurrence": True,
            "chat_id": CHAT,
            "scheduled": True,
        },
    ))
    assert scheduled_message_origin.is_scheduled_message(CHAT, MSG) is False


def test_unusable_send_results_record_nothing():
    assert scheduled_message_origin.note_scheduled_send(None) is False
    assert scheduled_message_origin.note_scheduled_send({"chat_id": CHAT}) is False
    assert scheduled_message_origin.note_scheduled_send({"id": 0, "chat_id": CHAT}) is False
    assert scheduled_message_origin.note_scheduled_send({"id": MSG, "chat_id": 0}) is False


def test_registry_expires_and_stays_bounded(monkeypatch):
    assert scheduled_message_origin.note_scheduled_send({"id": MSG, "chat_id": CHAT}) is True
    scheduled_message_origin._registry[(CHAT, MSG)] = (
        time.monotonic() - scheduled_message_origin.TTL_S - 1
    )
    assert scheduled_message_origin.is_scheduled_message(CHAT, MSG) is False

    monkeypatch.setattr(scheduled_message_origin, "MAX_ENTRIES", 2)
    for msg_id in range(MSG + 1, MSG + 6):
        scheduled_message_origin.note_scheduled_send({"id": msg_id, "chat_id": CHAT})
    assert len(scheduled_message_origin._registry) <= 2


# ── the engine refuses before any cost ──────────────────────────────────────

def test_scheduled_message_is_skipped_without_any_cost(monkeypatch):
    _settings(monkeypatch, probability=100)
    scheduled_message_origin.note_scheduled_send({"id": MSG, "chat_id": CHAT})
    catalog_calls = _catalog(monkeypatch)
    _forbid_send(monkeypatch)

    def draw_boom():
        raise AssertionError("a scheduled task message must not consume a draw")

    manager = FakeManager()
    outcome = _process(manager, draw=draw_boom)

    assert outcome["status"] == engine.STATUS_SCHEDULED_TASK
    assert manager.calls == []
    assert catalog_calls == []
    assert engine._scopes == {}


def test_exclusion_precedes_provider_resolution_and_settings(monkeypatch):
    scheduled_message_origin.note_scheduled_send({"id": MSG, "chat_id": CHAT})

    def settings_boom():
        raise AssertionError("settings must not be read for a scheduled message")

    monkeypatch.setattr(settings_service, "is_intelligent_reaction_enabled", settings_boom)
    monkeypatch.setattr(engine, "_resolve_manager", lambda manager: settings_boom())
    outcome = _process(FakeManager())
    assert outcome["status"] == engine.STATUS_SCHEDULED_TASK


def test_manual_message_with_identical_text_stays_eligible(monkeypatch):
    _settings(monkeypatch, probability=100)
    scheduled_message_origin.note_scheduled_send({"id": MSG, "chat_id": CHAT})
    _catalog(monkeypatch)
    sent = _send(monkeypatch)

    outcome = _process(FakeManager(), message=_message(id=MSG + 1))

    assert outcome["status"] == engine.STATUS_REACTED
    assert sent and sent[0][3] == MSG + 1


def test_scheduled_message_never_joins_an_in_flight_batch(monkeypatch):
    _settings(monkeypatch, probability=100)
    _catalog(monkeypatch)
    sent = _send(monkeypatch)
    scheduled_message_origin.note_scheduled_send({"id": MSG, "chat_id": CHAT})

    async def main():
        manager = _GateManager(
            json.dumps({"reaction": "👍"}),
            _batch_answer(2),
        )
        first = asyncio.create_task(_submit(_msg(MSG + 1, "first"), manager))
        await manager.wait_for_call(1)

        blocked = await _submit(_msg(MSG, "scheduled text"), manager)
        assert blocked["status"] == engine.STATUS_SCHEDULED_TASK

        followers = [
            asyncio.create_task(_submit(_msg(MSG + 2 + index, f"m{index}"), manager))
            for index in range(2)
        ]
        await _until(lambda: len(engine._scope_for(OWNER).pending) == 2)
        manager.release(0)
        await manager.wait_for_call(2)
        assert _prompt_count(manager.calls[1]) == 2
        assert "scheduled text" not in json.dumps(_payload(manager.calls[1]))
        manager.release(1)

        results = await asyncio.gather(first, *followers)
        assert [item["status"] for item in results] == [engine.STATUS_REACTED] * 3
        assert manager.max_in_flight == 1
        assert [call[3] for call in sent] == [MSG + 1, MSG + 2, MSG + 3]

    asyncio.run(main())
