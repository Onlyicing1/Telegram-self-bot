"""Recurring-task request efficiency — real paths, durable outcomes.

These tests answer three separate questions with the REAL scheduler →
TaskExecutionCoordinator → ToolExecutor path:

1. **AI cost.** A fixed-message task (no ``ai_instruction``) never reaches a
   provider; an explicitly dynamic task still prepares exactly once; and an
   ahead-of-time preparation for a multi-action task is never paid for,
   because the one-PreparedAction column could never store it.
2. **Database cost.** The already-loaded task/occurrence records are reused
   instead of re-read, the unconditional per-action audit writes are gone for
   a single-action chain, and the CAS guards that replace those reads still
   reject a stale snapshot. The Supabase tests drive the real repository
   against a transport double, so the assertions are about PostgREST calls,
   not a mock's method names.
3. **Durability.** The occurrence still ends ``succeeded`` with its complete
   action record, survives a scheduler reload, and a second scheduler never
   repeats the Telegram side effect.

No Telegram, Supabase, provider or Render request is made.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.ai.database.task_repository import (
    InMemoryTaskRepository,
    OccurrenceRecord,
    SupabaseTaskRepository,
)
from backend.ai.task_execution import TaskExecutionCoordinator
from backend.ai.task_scheduler import TaskScheduler
from backend.ai.tools.context import ToolContext
from backend.ai.tools.executor import ToolExecutor
from backend.ai.tools.registry import create_default_registry

OWNER = 7
NOW = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
TEXT = "hello"


def _task_data(**overrides: Any) -> dict[str, Any]:
    data = {
        "label": "Write Hello",
        "schedule_type": "once",
        "schedule": {"at": "2026-12-02T10:00:00", "timezone": "UTC"},
        "timezone": "UTC",
        "actions": [{"name": "send_message", "arguments": {"text": TEXT}}],
        "notification_destination": {},
        "next_run_at": NOW - timedelta(seconds=1),
    }
    data.update(overrides)
    return data


def _telegram() -> MagicMock:
    telegram = MagicMock()
    telegram.send_message = AsyncMock(return_value={"id": 1, "chat_id": OWNER})
    return telegram


def _coordinator(repo, telegram, preparator=None) -> TaskExecutionCoordinator:
    ctx = ToolContext(telegram=telegram, owner_id=OWNER, tz_str="UTC")
    registry = create_default_registry(ctx)
    return TaskExecutionCoordinator(
        repo, ToolExecutor(registry, ctx), OWNER, ctx, preparator=preparator
    )


class RecordingPreparator:
    """The preparation seam, recording every provider round it is asked for."""

    def __init__(self, prepared: list[dict[str, Any]] | None = None) -> None:
        self.requests: list[tuple[str, list]] = []
        self.prepared = prepared or []

    async def prepare(self, instruction, templates, *, owner_id, tz_str):
        self.requests.append((instruction, list(templates)))
        return [dict(action) for action in self.prepared]


class ExplodingPreparator:
    async def prepare(self, *args, **kwargs):
        raise AssertionError("a fixed-message task must never call a provider")


# ── AI cost ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_fixed_message_task_sends_through_tool_with_zero_provider_rounds():
    repo = InMemoryTaskRepository()
    await repo.create_task(OWNER, _task_data())
    telegram = _telegram()
    scheduler = TaskScheduler(
        repo, OWNER, _coordinator(repo, telegram, ExplodingPreparator())
    )

    assert await scheduler.run_once(NOW) == 1

    telegram.send_message.assert_awaited_once_with(OWNER, TEXT)
    occurrence = (await repo.list_occurrences(OWNER))[0]
    assert occurrence.status == "succeeded"
    assert occurrence.result_metadata["actions"][0]["tool"] == "send_message"
    assert occurrence.result_metadata["actions"][0]["status"] == "succeeded"


@pytest.mark.asyncio
async def test_dynamic_ai_task_still_generates_exactly_once_at_execution():
    repo = InMemoryTaskRepository()
    await repo.create_task(OWNER, _task_data(
        ai_instruction="Write a fresh one-line greeting.",
        actions=[{"name": "send_message", "arguments": {"text": ""}}],
    ))
    telegram = _telegram()
    preparator = RecordingPreparator(
        [{"name": "send_message", "arguments": {"text": "fresh greeting"}}]
    )
    scheduler = TaskScheduler(repo, OWNER, _coordinator(repo, telegram, preparator))

    assert await scheduler.run_once(NOW) == 1

    assert len(preparator.requests) == 1, "the boundary prepares exactly once"
    telegram.send_message.assert_awaited_once_with(OWNER, "fresh greeting")
    assert (await repo.list_occurrences(OWNER))[0].status == "succeeded"


@pytest.mark.asyncio
async def test_multi_action_prepare_ahead_spends_no_provider_round():
    """The one-PreparedAction column cannot store a multi-action result, so an
    ahead-of-time provider call would be paid for and discarded."""
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_data(
        ai_instruction="Prepare both actions.",
        actions=[
            {"name": "send_message", "arguments": {"text": ""}},
            {"name": "send_message", "arguments": {"text": ""}},
        ],
    ))
    occurrence = await repo.create_occurrence(OWNER, {
        "task_id": task.id,
        "occurrence_key": "multi",
        "definition_version": task.version,
        "action_snapshot": task.actions,
        "scheduled_for": NOW,
    })
    preparator = RecordingPreparator([{"name": "send_message", "arguments": {"text": "x"}}])
    coordinator = _coordinator(repo, _telegram(), preparator)

    assert await coordinator.prepare_ahead(occurrence) is None
    assert preparator.requests == []


@pytest.mark.asyncio
async def test_single_action_prepare_ahead_still_prepares_and_persists():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_data(
        ai_instruction="Write a fresh one-line greeting.",
        actions=[{"name": "send_message", "arguments": {"text": ""}}],
    ))
    occurrence = await repo.create_occurrence(OWNER, {
        "task_id": task.id,
        "occurrence_key": "single",
        "definition_version": task.version,
        "action_snapshot": task.actions,
        "scheduled_for": NOW,
    })
    preparator = RecordingPreparator(
        [{"name": "send_message", "arguments": {"text": "prepared"}}]
    )
    coordinator = _coordinator(repo, _telegram(), preparator)

    prepared = await coordinator.prepare_ahead(occurrence)

    assert prepared == [{"name": "send_message", "arguments": {"text": "prepared"}}]
    assert len(preparator.requests) == 1
    stored = await repo.get_occurrence(OWNER, task.id, "single")
    assert stored.preparation_metadata["action"]["arguments"] == {"text": "prepared"}


@pytest.mark.asyncio
async def test_edit_after_preparation_regenerates_instead_of_running_stale_content():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_data(
        ai_instruction="Write a fresh one-line greeting.",
        actions=[{"name": "send_message", "arguments": {"text": ""}}],
    ))
    occurrence = await repo.create_occurrence(OWNER, {
        "task_id": task.id,
        "occurrence_key": "edited",
        "definition_version": task.version,
        "action_snapshot": task.actions,
        "scheduled_for": NOW,
    })
    stale = RecordingPreparator(
        [{"name": "send_message", "arguments": {"text": "stale prepared"}}]
    )
    prepared = await _coordinator(repo, _telegram(), stale).prepare_ahead(occurrence)
    assert prepared == [{"name": "send_message", "arguments": {"text": "stale prepared"}}]

    # The owner edits the definition after preparation: the version bump makes
    # the persisted action stale, so the boundary must regenerate.
    await repo.update_task(OWNER, task.id, task.version, {
        "ai_instruction": "Write a fresh two-line greeting.",
    })
    claimed = await repo.claim_occurrence(OWNER, task.id, "edited")
    telegram = _telegram()
    fresh = RecordingPreparator(
        [{"name": "send_message", "arguments": {"text": "fresh after edit"}}]
    )
    result = await _coordinator(repo, telegram, fresh).execute(claimed)

    assert result.success and result.status == "succeeded"
    assert len(fresh.requests) == 1, "the stale prepared action must be re-proven against the edit"
    telegram.send_message.assert_awaited_once_with(OWNER, "fresh after edit")


# ── database cost: duplicate reads ─────────────────────────────────────────


class _FakeSupabaseClient:
    """A transport double that records every PostgREST builder execution."""

    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def table(self, name: str) -> "_FakeQuery":
        return _FakeQuery(self, name)

    def next_data(self) -> Any:
        return self._responses.pop(0) if self._responses else None


class _FakeQuery:
    def __init__(self, client: _FakeSupabaseClient, table: str) -> None:
        self._client = client
        self._table = table
        self._op = "select"
        self._payload = None
        self._filters: list[tuple[str, Any]] = []

    def select(self, *args, **kwargs): self._op = "select"; return self
    def insert(self, payload): self._op = "insert"; self._payload = payload; return self
    def update(self, payload): self._op = "update"; self._payload = payload; return self
    def delete(self): self._op = "delete"; return self
    def eq(self, column, value): self._filters.append((column, value)); return self
    def lte(self, *args, **kwargs): return self
    def in_(self, *args, **kwargs): return self
    def gt(self, *args, **kwargs): return self
    def order(self, *args, **kwargs): return self
    def limit(self, *args, **kwargs): return self
    def maybe_single(self): return self

    def execute(self):
        self._client.calls.append({
            "table": self._table,
            "op": self._op,
            "filters": list(self._filters),
            "payload": self._payload,
        })
        return SimpleNamespace(data=self._client.next_data())


def _occurrence_row(**overrides: Any) -> dict[str, Any]:
    stamp = "2026-12-02T10:00:00+00:00"
    row = {
        "id": 11,
        "task_id": 5,
        "owner_id": OWNER,
        "occurrence_key": "k",
        "definition_version": 1,
        "action_snapshot": [{"name": "send_message", "arguments": {"text": TEXT}}],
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
        "created_at": stamp,
        "updated_at": stamp,
    }
    row.update(overrides)
    return row


def _task_row(**overrides: Any) -> dict[str, Any]:
    stamp = "2026-12-02T10:00:00+00:00"
    row = {
        "id": 5,
        "owner_id": OWNER,
        "label": "Write Hello",
        "schedule_type": "interval",
        "schedule": {"seconds": 240},
        "timezone": "UTC",
        "actions": [{"name": "send_message", "arguments": {"text": TEXT}}],
        "notification_destination": {},
        "status": "active",
        "version": 1,
        "next_run_at": "2026-12-02T10:04:00+00:00",
        "created_at": stamp,
        "updated_at": stamp,
        "terminal_at": None,
        "ai_instruction": None,
    }
    row.update(overrides)
    return row


@pytest.mark.asyncio
async def test_create_occurrence_with_loaded_task_skips_task_reread():
    memory = InMemoryTaskRepository()
    task = await memory.create_task(OWNER, _task_data())
    client = _FakeSupabaseClient([None, [_occurrence_row(task_id=task.id)]])
    repo = SupabaseTaskRepository(client)

    created = await repo.create_occurrence(OWNER, {
        "task_id": task.id,
        "occurrence_key": "k",
        "definition_version": task.version,
        "action_snapshot": task.actions,
        "scheduled_for": NOW,
    }, task=task)

    assert created.status == "claimed"
    assert [(call["table"], call["op"]) for call in client.calls] == [
        ("ai_task_occurrences", "select"),  # idempotency read (still required)
        ("ai_task_occurrences", "insert"),
    ], "the already-loaded task must not be fetched again"


@pytest.mark.asyncio
async def test_claim_with_occurrence_snapshot_issues_one_cas_write():
    client = _FakeSupabaseClient([[
        _occurrence_row(status="running", claimed_at="2026-12-02T10:00:01+00:00",
                        started_at="2026-12-02T10:00:01+00:00")
    ]])
    repo = SupabaseTaskRepository(client)
    occurrence = OccurrenceRecord(
        id=11, task_id=5, owner_id=OWNER, occurrence_key="k",
        definition_version=1,
        action_snapshot=[{"name": "send_message", "arguments": {"text": TEXT}}],
        scheduled_for=NOW, status="claimed",
    )

    claimed = await repo.claim_occurrence(OWNER, 5, "k", occurrence=occurrence)

    assert claimed is not None and claimed.status == "running"
    assert len(client.calls) == 1
    assert client.calls[0]["op"] == "update"
    assert ("status", "claimed") in client.calls[0]["filters"]


@pytest.mark.asyncio
async def test_transition_with_current_snapshot_issues_one_cas_write():
    client = _FakeSupabaseClient([[
        _occurrence_row(status="succeeded", finished_at="2026-12-02T10:00:02+00:00")
    ]])
    repo = SupabaseTaskRepository(client)
    current = OccurrenceRecord(
        id=11, task_id=5, owner_id=OWNER, occurrence_key="k",
        definition_version=1,
        action_snapshot=[{"name": "send_message", "arguments": {"text": TEXT}}],
        scheduled_for=NOW, status="running",
    )

    updated = await repo.transition_occurrence(
        OWNER, 5, "k", "succeeded", current=current,
        result_metadata={"actions": []},
    )

    assert updated is not None and updated.status == "succeeded"
    assert len(client.calls) == 1
    assert client.calls[0]["op"] == "update"
    assert ("status", "running") in client.calls[0]["filters"]


@pytest.mark.asyncio
async def test_advance_with_loaded_task_skips_task_reread():
    client = _FakeSupabaseClient([[_task_row(version=2)]])
    repo = SupabaseTaskRepository(client)
    memory = InMemoryTaskRepository()
    current = await memory.create_task(OWNER, _task_data())

    advanced = await repo.advance_next_run(
        OWNER, current.id, current.version, NOW + timedelta(minutes=4), current=current
    )

    assert advanced is not None and advanced.version == 2
    assert len(client.calls) == 1
    assert client.calls[0]["table"] == "ai_tasks"
    assert client.calls[0]["op"] == "update"
    assert ("version", current.version) in client.calls[0]["filters"]


@pytest.mark.asyncio
async def test_advance_with_a_stale_snapshot_is_refused_without_writing():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_data(next_run_at=NOW + timedelta(minutes=4)))
    stale = task  # version 1 snapshot
    await repo.update_task(OWNER, task.id, task.version, {"label": "Edited"})

    refused = await repo.advance_next_run(
        OWNER, task.id, stale.version, NOW + timedelta(minutes=8), current=stale
    )

    assert refused is None
    stored = await repo.get_task(OWNER, task.id)
    assert stored.version == 2
    assert stored.next_run_at == NOW + timedelta(minutes=4), "no stale write landed"


# ── database cost: the single-action execution shape ───────────────────────


class _CountingRepo(InMemoryTaskRepository):
    def __init__(self) -> None:
        super().__init__()
        self.get_task_calls = 0
        self.claims = 0
        self.transitions = 0

    async def get_task(self, owner_id, task_id):
        self.get_task_calls += 1
        return await super().get_task(owner_id, task_id)

    async def claim_occurrence(self, owner_id, task_id, occurrence_key, **kwargs):
        self.claims += 1
        return await super().claim_occurrence(owner_id, task_id, occurrence_key, **kwargs)

    async def transition_occurrence(self, owner_id, task_id, occurrence_key, status, **kwargs):
        self.transitions += 1
        return await super().transition_occurrence(
            owner_id, task_id, occurrence_key, status, **kwargs
        )


@pytest.mark.asyncio
async def test_single_action_occurrence_reuses_the_loaded_task_and_one_write():
    repo = _CountingRepo()
    task = await repo.create_task(OWNER, _task_data(
        schedule_type="interval", schedule={"seconds": 240},
        next_run_at=NOW - timedelta(seconds=1),
    ))
    telegram = _telegram()
    scheduler = TaskScheduler(repo, OWNER, _coordinator(repo, telegram))

    assert await scheduler.run_once(NOW) == 1

    assert telegram.send_message.await_count == 1
    assert repo.get_task_calls == 1, "only the coordinator's destination read remains"
    assert repo.claims == 1
    assert repo.transitions == 1, "the terminal write carries the action record"
    stored = await repo.get_occurrence(OWNER, task.id, scheduler_key(task, NOW))
    assert stored.status == "succeeded"
    assert stored.result_metadata["actions"][0]["status"] == "succeeded"


def scheduler_key(task, reference: datetime) -> str:
    from backend.ai.task_scheduler import occurrence_key

    return occurrence_key(task.id, reference - timedelta(seconds=1))


@pytest.mark.asyncio
async def test_reloaded_scheduler_does_not_repeat_the_send():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_data(
        schedule_type="interval", schedule={"seconds": 240},
        next_run_at=NOW - timedelta(seconds=1),
    ))
    telegram = _telegram()
    first = TaskScheduler(repo, OWNER, _coordinator(repo, telegram))
    assert await first.run_once(NOW) == 1
    assert telegram.send_message.await_count == 1

    # A restart: a brand-new scheduler and coordinator over the same durable
    # repository. Recovery sees no unfinished occurrence and the advanced
    # boundary is in the future, so nothing is replayed.
    second = TaskScheduler(repo, OWNER, _coordinator(repo, telegram))
    assert await second.recover() == 0
    assert await second.run_once(NOW) == 0
    assert telegram.send_message.await_count == 1

    stored_task = await repo.get_task(OWNER, task.id)
    assert stored_task.next_run_at is not None and stored_task.next_run_at > NOW
    occurrences = await repo.list_occurrences(OWNER, task.id)
    assert [occurrence.status for occurrence in occurrences] == ["succeeded"]
