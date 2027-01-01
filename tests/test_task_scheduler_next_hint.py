"""Scheduler wake economy — the due-task query is skipped only when it is empty.

A wake previously issued ``list_due_tasks`` on every poll even when the next
task boundary was hours away. The scheduler now reads the advisory
``next_run_hint`` first and skips the due-task query only when that boundary is
still in the future.

Contract under test:

- a future boundary skips the query and does not execute anything;
- the skipped wake reuses its hint for the sleep (no second read);
- an idle wake (no active task) reads the hint once and skips the due query;
- a due boundary still runs the query and executes the task at its boundary;
- a due wake that advanced a boundary refreshes the hint before the sleep;
- retry processing is never skipped when a retry is due, even while the
  boundary is ahead (an idle retry hint now skips only the empty query);
- a hint read failure falls back to the query (never hides due work);
- the in-memory hint includes a boundary that is already due.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.ai.database.task_repository import InMemoryTaskRepository
from backend.ai.task_scheduler import WAKE_INTERVAL_SECONDS, TaskScheduler

OWNER = 5150
BASE = datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc)


def task_data(**overrides):
    value = {
        "label": "Recurring",
        "schedule_type": "interval",
        "schedule": {"seconds": 3600},
        "timezone": "UTC",
        "next_run_at": BASE + timedelta(hours=1),
        "actions": [{"name": "send_message", "arguments": {"text": "hi"}}],
        "notification_destination": {"chat_id": 1},
    }
    value.update(overrides)
    return value


class _HintRepo(InMemoryTaskRepository):
    """In-memory store whose advisory hint is fixed by the test."""

    def __init__(self, hint: datetime | None) -> None:
        super().__init__()
        self.hint = hint
        self.hint_queries = 0
        self.due_queries = 0

    async def next_run_hint(self, owner_id):
        self.hint_queries += 1
        return self.hint

    async def list_due_tasks(self, owner_id, now, limit=10):
        self.due_queries += 1
        return await super().list_due_tasks(owner_id, now, limit)


class _CountingRepo(InMemoryTaskRepository):
    """In-memory store that counts EVERY repository read of one wake."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = {"retries": 0, "hint": 0, "due": 0}

    @property
    def total(self) -> int:
        return sum(self.reads.values())

    async def list_due_retry_occurrences(self, owner_id, now, limit=10):
        self.reads["retries"] += 1
        return await super().list_due_retry_occurrences(owner_id, now, limit)

    async def next_run_hint(self, owner_id):
        self.reads["hint"] += 1
        return await super().next_run_hint(owner_id)

    async def list_due_tasks(self, owner_id, now, limit=10):
        self.reads["due"] += 1
        return await super().list_due_tasks(owner_id, now, limit)


async def _wake_reads(scheduler, repo: _CountingRepo, now: datetime) -> dict:
    await scheduler.run_once(now)
    await scheduler._sleep_seconds()
    return dict(repo.reads)


class _BrokenHintRepo(_HintRepo):
    async def next_run_hint(self, owner_id):
        self.hint_queries += 1
        raise RuntimeError("hint unavailable")


class _Coordinator:
    """Claims nothing itself; the scheduler's CAS already ran."""

    def __init__(self, repo) -> None:
        self.repo = repo
        self.executed: list[str] = []

    async def execute(self, occurrence, *, now=None):
        self.executed.append(occurrence.occurrence_key)
        await self.repo.transition_occurrence(
            OWNER, occurrence.task_id, occurrence.occurrence_key, "succeeded"
        )
        return SimpleNamespace(status="succeeded")


@pytest.mark.asyncio
async def test_a_future_boundary_skips_the_due_task_query():
    repo = _HintRepo(BASE + timedelta(minutes=30))
    await repo.create_task(OWNER, task_data())
    coordinator = _Coordinator(repo)
    scheduler = TaskScheduler(repo, OWNER, execution_coordinator=coordinator)

    assert await scheduler.run_once(BASE) == 0
    assert repo.due_queries == 0
    assert coordinator.executed == []


@pytest.mark.asyncio
async def test_the_skipped_wake_reuses_its_hint_for_the_sleep():
    repo = _HintRepo(BASE + timedelta(hours=2))
    await repo.create_task(OWNER, task_data())
    scheduler = TaskScheduler(repo, OWNER)

    await scheduler.run_once(BASE)
    assert repo.hint_queries == 1

    assert await scheduler._sleep_seconds() == WAKE_INTERVAL_SECONDS
    assert repo.hint_queries == 1, "the sleep re-read a hint the wake just proved"


@pytest.mark.asyncio
async def test_a_due_boundary_still_queries_and_executes_at_its_boundary():
    repo = _HintRepo(BASE)
    task = await repo.create_task(OWNER, task_data(next_run_at=BASE))
    coordinator = _Coordinator(repo)
    scheduler = TaskScheduler(repo, OWNER, execution_coordinator=coordinator)

    assert await scheduler.run_once(BASE) == 1
    assert repo.due_queries >= 1
    assert coordinator.executed == [f"{task.id}:{BASE.isoformat()}"]
    assert (await repo.get_task(OWNER, task.id)).next_run_at == BASE + timedelta(hours=1)


@pytest.mark.asyncio
async def test_a_due_retry_is_processed_while_the_task_boundary_is_ahead():
    repo = _HintRepo(BASE + timedelta(hours=1))
    task = await repo.create_task(OWNER, task_data())
    row = await repo.create_occurrence(OWNER, {
        "task_id": task.id,
        "occurrence_key": "k",
        "definition_version": 1,
        "action_snapshot": task.actions,
        "scheduled_for": BASE,
    })
    await repo.claim_occurrence(OWNER, task.id, row.occurrence_key)
    await repo.transition_occurrence(
        OWNER, task.id, "k", "retry_pending", retry_at=BASE, attempt=2
    )
    coordinator = _Coordinator(repo)
    scheduler = TaskScheduler(repo, OWNER, execution_coordinator=coordinator)

    assert await scheduler.run_once(BASE) == 1
    assert coordinator.executed == ["k"]
    assert repo.due_queries == 0


@pytest.mark.asyncio
async def test_a_hint_failure_falls_back_to_the_due_task_query():
    repo = _BrokenHintRepo(BASE + timedelta(hours=1))
    task = await repo.create_task(OWNER, task_data(next_run_at=BASE))
    coordinator = _Coordinator(repo)
    scheduler = TaskScheduler(repo, OWNER, execution_coordinator=coordinator)

    assert await scheduler.run_once(BASE) == 1
    assert repo.due_queries >= 1, "a failed hint must never skip the due query"
    assert coordinator.executed == [f"{task.id}:{BASE.isoformat()}"]


@pytest.mark.asyncio
async def test_a_future_boundary_wake_costs_one_read():
    repo = _CountingRepo()
    await repo.create_task(OWNER, task_data())
    scheduler = TaskScheduler(repo, OWNER)

    reads = await _wake_reads(scheduler, repo, BASE)
    assert reads == {"retries": 0, "hint": 1, "due": 0}


@pytest.mark.asyncio
async def test_an_idle_wake_with_no_task_costs_one_read():
    repo = _CountingRepo()
    scheduler = TaskScheduler(repo, OWNER)

    reads = await _wake_reads(scheduler, repo, BASE)
    assert reads == {"retries": 0, "hint": 1, "due": 0}
    assert repo.total == 1, "an idle wake must not query due retries/tasks or re-read the hint"
    assert await scheduler._sleep_seconds() == WAKE_INTERVAL_SECONDS


@pytest.mark.asyncio
async def test_a_due_wake_refreshes_the_hint_it_invalidated():
    repo = _CountingRepo()
    await repo.create_task(OWNER, task_data(next_run_at=BASE))
    coordinator = _Coordinator(repo)
    scheduler = TaskScheduler(repo, OWNER, execution_coordinator=coordinator)

    await scheduler.run_once(BASE)
    assert repo.reads["hint"] == 1
    assert repo.reads["due"] == 2, "the sweep re-queries until nothing is due"

    # The sweep advanced the boundary, so the pre-sweep hint is stale and the
    # sleep reads the new nearest boundary exactly once.
    assert await scheduler._sleep_seconds() == WAKE_INTERVAL_SECONDS
    assert repo.reads["hint"] == 2


@pytest.mark.asyncio
async def test_the_in_memory_hint_never_hides_a_due_boundary():
    repo = InMemoryTaskRepository()
    overdue = datetime.now(timezone.utc) - timedelta(minutes=5)
    await repo.create_task(OWNER, task_data(next_run_at=overdue))
    await repo.create_task(OWNER, task_data(label="later", next_run_at=overdue + timedelta(hours=1)))

    assert await repo.next_run_hint(OWNER) == overdue
