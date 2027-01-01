"""Strict mandatory creation-chat scope for Event Tasks.

Every Event Task is permanently scoped to the exact Telegram chat where it was
created. These tests prove the scope is persisted independently of the
AI-generated trigger, enforced before any direction/content matching, immutable
after creation, required at creation, and fail-closed for legacy rows whose
scope cannot be recovered.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.ai.database.task_repository import (
    InMemoryTaskRepository,
    SupabaseTaskRepository,
    TaskRecord,
)
from backend.ai.scheduling import EVENT_SCOPE_KEY
from backend.ai.task_creation import TaskCreationError, TaskCreationService, TaskEventScopeError
from backend.ai.task_event_dispatcher import TaskEventDispatcher, event_occurrence_key
from backend.ai.task_execution import TaskExecutionCoordinator
from backend.ai.task_management import TaskManagementService
from backend.ai.task_management_interface import inspect_text, list_text
from backend.ai.tools.context import ToolContext
from backend.ai.tools.executor import ToolExecutor
from backend.ai.tools.registry import create_default_registry
from tests.test_task_repository import FakeClient, row_task

OWNER = 10
CHAT_A = -100111
CHAT_B = -100222
SENDER = 42
NOW = datetime(2027, 1, 1, 10, 0, tzinfo=timezone.utc)
ACTIONS = [{"name": "send_message", "arguments": {"text": "handled"}}]


def _candidate(*, trigger_chat_id=None, direction="incoming", contains=("urgent",), extra=None):
    trigger = {
        "type": "telegram_message",
        "sender_id": SENDER,
        "contains": list(contains),
        "direction": direction,
    }
    if trigger_chat_id is not None:
        trigger["chat_id"] = trigger_chat_id
    data = {
        "label": "event automation",
        "schedule_type": "event",
        "schedule": {"trigger": trigger},
        "timezone": "Asia/Tehran",
        "actions": list(ACTIONS),
        "notification_destination": {},
    }
    if extra:
        data.update(extra)
    return data


def _event(**overrides):
    context = {
        "chat_id": CHAT_A,
        "sender_id": SENDER,
        "message_id": 5,
        "text": "this is urgent",
        "has_media": False,
        "is_reply": False,
        "out": False,
        "date": NOW,
    }
    context.update(overrides)
    return context


def _dispatcher_and_repo():
    telegram = MagicMock()
    telegram.send_message = AsyncMock(return_value={"id": 1})
    context = ToolContext(
        telegram=telegram, owner_id=OWNER, tz_str="Asia/Tehran", client=None
    )
    registry = create_default_registry(context)
    executor = ToolExecutor(registry, context)
    repo = InMemoryTaskRepository()
    coordinator = TaskExecutionCoordinator(repo, executor, OWNER, context)
    dispatcher = TaskEventDispatcher(repo, OWNER, coordinator)
    return dispatcher, repo, telegram


@pytest.mark.asyncio
async def test_created_task_matches_only_its_creation_chat():
    dispatcher, repo, telegram = _dispatcher_and_repo()
    task = await TaskCreationService(repo, OWNER).create(
        _candidate(), NOW, creation_chat_id=CHAT_A
    )
    assert task.event_chat_id == CHAT_A
    assert task.schedule["trigger"]["chat_id"] == CHAT_A

    assert await dispatcher.handle_event(_event(chat_id=CHAT_B, message_id=6)) == 0
    assert await repo.list_occurrences(OWNER) == []
    telegram.send_message.assert_not_called()

    assert await dispatcher.handle_event(_event(chat_id=CHAT_A)) == 1
    occurrences = await repo.list_occurrences(OWNER)
    assert len(occurrences) == 1
    assert occurrences[0].occurrence_key == event_occurrence_key(task.id, CHAT_A, 5)
    telegram.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_trigger_without_chat_id_is_still_restricted_to_creation_chat():
    dispatcher, repo, _ = _dispatcher_and_repo()
    candidate = _candidate()
    assert "chat" not in candidate["schedule"]["trigger"]
    assert "chat_id" not in candidate["schedule"]["trigger"]
    task = await TaskCreationService(repo, OWNER).create(
        candidate, NOW, creation_chat_id=CHAT_A
    )
    assert task.event_chat_id == CHAT_A
    assert task.schedule["trigger"]["chat_id"] == CHAT_A

    assert await dispatcher.handle_event(_event(chat_id=CHAT_B)) == 0
    assert await dispatcher.handle_event(_event(chat_id=CHAT_A)) == 1
    assert len(await repo.list_occurrences(OWNER)) == 1


@pytest.mark.asyncio
async def test_ai_candidate_cannot_supply_or_override_scope():
    repo = InMemoryTaskRepository()
    service = TaskCreationService(repo, OWNER)

    with pytest.raises(TaskCreationError):
        await service.create(
            _candidate(extra={"event_chat_id": CHAT_B}), NOW, creation_chat_id=CHAT_A
        )
    with pytest.raises(TaskEventScopeError):
        await service.create(
            _candidate(trigger_chat_id=CHAT_B), NOW, creation_chat_id=CHAT_A
        )
    override = _candidate()
    override["schedule"][EVENT_SCOPE_KEY] = CHAT_B
    with pytest.raises(TaskEventScopeError):
        await service.create(override, NOW, creation_chat_id=CHAT_A)
    assert await repo.list_tasks(OWNER) == []


@pytest.mark.asyncio
async def test_scope_is_immutable_and_update_cannot_retarget_trigger_chat():
    repo = InMemoryTaskRepository()
    service = TaskCreationService(repo, OWNER)
    task = await service.create(_candidate(), NOW, creation_chat_id=CHAT_A)

    with pytest.raises(ValueError):
        await repo.update_task(
            OWNER, task.id, task.version, {"event_chat_id": CHAT_B}
        )

    management = TaskManagementService(repo, OWNER)
    with pytest.raises(TaskEventScopeError):
        await management.update_definition(
            task.id, task.version,
            _candidate(trigger_chat_id=CHAT_B), NOW,
        )
    stored = await repo.get_task(OWNER, task.id)
    assert stored.event_chat_id == CHAT_A
    assert stored.schedule["trigger"]["chat_id"] == CHAT_A

    # A valid in-chat definition edit keeps the creation chat scope.
    updated = await management.update_definition(
        task.id, stored.version, _candidate(contains=("done",)), NOW
    )
    assert updated is not None
    assert updated.event_chat_id == CHAT_A
    assert updated.schedule["trigger"]["chat_id"] == CHAT_A


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [None, 0, True])
async def test_creation_fails_closed_when_creation_chat_is_unresolved(scope):
    repo = InMemoryTaskRepository()
    with pytest.raises(TaskEventScopeError):
        await TaskCreationService(repo, OWNER).create(
            _candidate(), NOW, creation_chat_id=scope
        )
    assert await repo.list_tasks(OWNER) == []


@pytest.mark.asyncio
async def test_repository_refuses_event_creation_without_scope():
    repo = InMemoryTaskRepository()
    data = _candidate()
    with pytest.raises(ValueError):
        await repo.create_task(OWNER, data)
    assert await repo.list_tasks(OWNER) == []


@pytest.mark.asyncio
async def test_legacy_task_without_scope_fails_closed_and_is_reported(caplog):
    dispatcher, repo, telegram = _dispatcher_and_repo()
    # Simulate an existing durable row written before the scope column existed.
    repo._tasks[1] = TaskRecord(
        1, OWNER, "legacy event", "event",
        {"trigger": {
            "type": "telegram_message", "sender_id": SENDER,
            "chat_id": CHAT_A, "contains": ["urgent"], "direction": "incoming",
        }},
        "Asia/Tehran", list(ACTIONS), {},
    )
    repo._next_task_id = 2

    with caplog.at_level(logging.WARNING):
        assert await dispatcher.handle_event(_event(chat_id=CHAT_A)) == 0
    assert await repo.list_occurrences(OWNER) == []
    telegram.send_message.assert_not_called()
    assert "event_scope_missing" in caplog.text
    assert "task_id=1" in caplog.text

    shown = await inspect_text(TaskManagementService(repo, OWNER), 1)
    assert "Scope: unavailable" in shown
    assert "execution blocked" in shown
    listed = await list_text(TaskManagementService(repo, OWNER))
    assert "Scope: unavailable" in listed


@pytest.mark.asyncio
async def test_durable_legacy_event_row_without_scope_fails_closed(caplog):
    client = FakeClient([row_task(
        id=7, owner_id=OWNER, schedule_type="event",
        schedule={
            "trigger": {
                "type": "telegram_message", "sender_id": SENDER,
                "chat_id": CHAT_A, "contains": ["urgent"], "direction": "incoming",
            }
        },
    )])
    repo = SupabaseTaskRepository(client, InMemoryTaskRepository())
    dispatcher = TaskEventDispatcher(repo, OWNER)
    with caplog.at_level(logging.WARNING):
        assert await dispatcher.handle_event(_event(chat_id=CHAT_A)) == 0
    assert repo.fallback_active is False
    assert "event_scope_missing" in caplog.text
    assert await repo.list_occurrences(OWNER) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "direction,out",
    [("incoming", False), ("outgoing", True), ("any", True)],
)
async def test_every_direction_is_blocked_outside_the_creation_chat(direction, out):
    dispatcher, repo, telegram = _dispatcher_and_repo()
    await TaskCreationService(repo, OWNER).create(
        _candidate(direction=direction), NOW, creation_chat_id=CHAT_A
    )

    assert await dispatcher.handle_event(
        _event(chat_id=CHAT_B, message_id=10, out=False)
    ) == 0
    assert await dispatcher.handle_event(
        _event(chat_id=CHAT_B, message_id=11, out=True)
    ) == 0
    assert await repo.list_occurrences(OWNER) == []
    telegram.send_message.assert_not_called()

    assert await dispatcher.handle_event(
        _event(chat_id=CHAT_A, message_id=12, out=out)
    ) == 1
    assert len(await repo.list_occurrences(OWNER)) == 1


@pytest.mark.asyncio
async def test_existing_event_functionality_within_the_creation_chat_remains():
    dispatcher, repo, telegram = _dispatcher_and_repo()
    task = await TaskCreationService(repo, OWNER).create(
        _candidate(), NOW, creation_chat_id=CHAT_A
    )

    assert await dispatcher.handle_event(_event(chat_id=CHAT_A, sender_id=999)) == 0
    assert await dispatcher.handle_event(_event(chat_id=CHAT_A, text="nothing here")) == 0
    assert await dispatcher.handle_event(_event(chat_id=CHAT_A)) == 1
    # Existing duplicate-delivery protection still holds inside the scope.
    assert await dispatcher.handle_event(_event(chat_id=CHAT_A)) == 0
    occurrences = await repo.list_occurrences(OWNER)
    assert len(occurrences) == 1
    assert occurrences[0].task_id == task.id
    assert occurrences[0].status == "succeeded"
    telegram.send_message.assert_awaited_once()
