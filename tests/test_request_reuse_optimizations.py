"""Focused regressions for task/occurrence reuse and insert-first creation."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from backend.ai.database.task_repository import (
    InMemoryTaskRepository,
    SupabaseTaskRepository,
)
from backend.ai.task_event_dispatcher import TaskEventDispatcher

OWNER = 7
NOW = datetime(2026, 12, 31, 10, 0, tzinfo=timezone.utc)
ACTIONS = [{"name": "send_message", "arguments": {"text": "hello"}}]


def _task(**overrides):
    values = {
        "id": 5,
        "owner_id": OWNER,
        "label": "reuse",
        "status": "active",
        "schedule_type": "interval",
        "schedule": {"seconds": 60},
        "timezone": "UTC",
        "next_run_at": NOW,
        "actions": ACTIONS,
        "notification_destination": {},
        "version": 1,
        "model_routing": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _task_data():
    return {
        "label": "reuse",
        "status": "active",
        "schedule_type": "interval",
        "schedule": {"seconds": 60},
        "timezone": "UTC",
        "next_run_at": NOW,
        "actions": ACTIONS,
        "notification_destination": {},
    }


def _occurrence_row(**overrides):
    stamp = "2026-12-31T10:00:00+00:00"
    row = {
        "id": 11,
        "task_id": 5,
        "owner_id": OWNER,
        "occurrence_key": "k",
        "definition_version": 1,
        "action_snapshot": ACTIONS,
        "scheduled_for": stamp,
        "status": "claimed",
        "attempt": 1,
        "claimed_at": None,
        "started_at": None,
        "finished_at": None,
        "retry_at": None,
        "error_metadata": {},
        "result_metadata": {},
        "preparation_metadata": {},
        "model_routing": {},
        "created_at": stamp,
        "updated_at": stamp,
    }
    row.update(overrides)
    return row


class _DuplicateKeyError(RuntimeError):
    code = "23505"


class _OtherDatabaseError(RuntimeError):
    code = "42501"


class _Query:
    def __init__(self, client, table):
        self._client = client
        self._table = table
        self._op = "select"
        self._payload = None
        self._filters = []

    def select(self, *args, **kwargs): self._op = "select"; return self
    def insert(self, payload): self._op = "insert"; self._payload = payload; return self
    def update(self, payload): self._op = "update"; self._payload = payload; return self
    def eq(self, column, value): self._filters.append((column, value)); return self
    def maybe_single(self): return self
    def order(self, *args, **kwargs): return self
    def limit(self, *args, **kwargs): return self

    def execute(self):
        self._client.calls.append({
            "table": self._table,
            "op": self._op,
            "payload": self._payload,
            "filters": list(self._filters),
        })
        if self._client.responses:
            response = self._client.responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return SimpleNamespace(data=response)
        return SimpleNamespace(data=None)


class _Client:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def table(self, name):
        return _Query(self, name)


@pytest.mark.asyncio
async def test_dispatcher_passes_loaded_task_and_occurrence():
    class _Repo:
        def __init__(self):
            self.create_kwargs = {}
            self.claim_kwargs = {}
            self.created = None

        async def create_occurrence(self, owner_id, data, *, task=None):
            self.create_kwargs = {"owner_id": owner_id, "data": data, "task": task}
            self.created = SimpleNamespace(
                owner_id=owner_id,
                task_id=data["task_id"],
                occurrence_key=data["occurrence_key"],
                status="claimed",
                attempt=1,
            )
            return self.created

        async def claim_occurrence(self, owner_id, task_id, occurrence_key, *, occurrence=None):
            self.claim_kwargs = {"occurrence": occurrence}
            return SimpleNamespace(
                owner_id=owner_id,
                task_id=task_id,
                occurrence_key=occurrence_key,
                status="running",
                attempt=1,
            )

    class _Coordinator:
        async def execute(self, occurrence):
            return SimpleNamespace(status="succeeded", success=True)

    repo = _Repo()
    dispatcher = TaskEventDispatcher(repo, OWNER, _Coordinator())
    task = _task()

    executed = await dispatcher._dispatch(
        task, {"chat_id": -100, "message_id": 9, "date": NOW}
    )

    assert executed == 1
    assert repo.create_kwargs["task"] is task, "the matched task row must be reused"
    assert repo.claim_kwargs["occurrence"] is repo.created, (
        "the created occurrence snapshot must be reused by the claim"
    )


@pytest.mark.asyncio
async def test_create_occurrence_is_insert_first_with_loaded_task():
    client = _Client([[_occurrence_row()]])
    repo = SupabaseTaskRepository(client)
    task = _task()

    created = await repo.create_occurrence(OWNER, {
        "task_id": task.id,
        "occurrence_key": "k",
        "definition_version": task.version,
        "action_snapshot": task.actions,
        "scheduled_for": NOW,
    }, task=task)

    assert created.status == "claimed"
    assert [call["op"] for call in client.calls] == ["insert"], (
        "no pre-insert existence GET and no task re-read"
    )


@pytest.mark.asyncio
async def test_duplicate_key_23505_fetches_and_returns_existing_row():
    wrapped = RuntimeError("insert failed")
    wrapped.__cause__ = _DuplicateKeyError("duplicate key value violates unique constraint")
    existing_row = _occurrence_row(status="succeeded", result_metadata={"actions": []})
    client = _Client([wrapped, [existing_row]])
    fallback = InMemoryTaskRepository()
    repo = SupabaseTaskRepository(client, fallback)
    task = _task()

    created = await repo.create_occurrence(OWNER, {
        "task_id": task.id,
        "occurrence_key": "k",
        "definition_version": task.version,
        "action_snapshot": task.actions,
        "scheduled_for": NOW,
    }, task=task)

    assert created.id == 11
    assert created.status == "succeeded"
    assert [call["op"] for call in client.calls] == ["insert", "select"]
    assert repo.fallback_active is False
    assert await fallback.list_occurrences(OWNER) == []


@pytest.mark.asyncio
async def test_unrelated_insert_error_is_not_treated_as_a_duplicate():
    client = _Client([_OtherDatabaseError("permission denied")])
    fallback = InMemoryTaskRepository()
    task = await fallback.create_task(OWNER, _task_data())
    repo = SupabaseTaskRepository(client, fallback)

    created = await repo.create_occurrence(OWNER, {
        "task_id": task.id,
        "occurrence_key": "k",
        "definition_version": task.version,
        "action_snapshot": task.actions,
        "scheduled_for": NOW,
    }, task=task)

    assert created.task_id == task.id
    assert [call["op"] for call in client.calls] == ["insert"]
    assert repo.fallback_active is True
    assert len(await fallback.list_occurrences(OWNER)) == 1
