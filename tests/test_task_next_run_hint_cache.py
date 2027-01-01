"""Owner-scoped next-run hint cache — request counts and correctness.

``SupabaseTaskRepository.next_run_hint_state`` used to issue one ``ai_tasks``
select on every scheduler wake. A successful, healthy durable answer is now
cached per owner for a bounded monotonic TTL and invalidated write-through by
every task mutation that can change the next scheduled run.

Contract under test (repository boundary, real ``SupabaseTaskRepository``):

- consecutive scheduler wake cycles reuse one hint read;
- an expired entry forces a fresh durable read;
- creation, schedule/definition update, pause/resume, deletion and
  ``advance_next_run`` invalidate the owner's hint immediately;
- failed mutations do not disturb a valid cached hint;
- an in-flight read started before a mutation cannot publish stale data;
- owners are isolated, including in-flight fills, and the map is bounded;
- cold, failed, malformed and degraded reads are never cached.
"""
from __future__ import annotations

import asyncio
import copy
import types
from datetime import datetime, timedelta, timezone

import pytest

from backend.ai.database.task_repository import (
    InMemoryTaskRepository,
    SupabaseTaskRepository,
)
from backend.ai.task_scheduler import TaskScheduler
from tests.test_task_repository import FakeClient, row_task, task_data

pytestmark = pytest.mark.asyncio

OWNER = 10
OTHER_OWNER = 11
BASE = datetime(2026, 9, 12, 12, 0, tzinfo=timezone.utc)
H1 = BASE + timedelta(hours=1)
H2 = BASE + timedelta(hours=2)
H3 = BASE + timedelta(hours=3)


def _repo(client, fallback=None) -> SupabaseTaskRepository:
    return SupabaseTaskRepository(client, fallback or InMemoryTaskRepository())


def _scheduled_row(owner_id=OWNER, **overrides):
    values = dict(
        id=7,
        owner_id=owner_id,
        status="active",
        schedule_type="interval",
        schedule={"seconds": 3600},
        next_run_at=H1.isoformat(),
    )
    values.update(overrides)
    return row_task(**values)


@pytest.fixture()
def labels(monkeypatch):
    """Record every DB call-site label while still executing the call."""
    import backend.db.client as db_client

    seen: list[str] = []

    async def _run_sync(fn, *args, timeout=None, egress_label="", **kwargs):
        seen.append(egress_label)
        return fn()

    monkeypatch.setattr(db_client, "run_sync_db", _run_sync)
    return seen


@pytest.fixture()
def clock(monkeypatch):
    from backend.ai.database import task_repository as repo_module

    now = [1000.0]
    monkeypatch.setattr(
        repo_module, "time", types.SimpleNamespace(monotonic=lambda: now[0])
    )
    return now


# ── hit across wake cycles and expiry ──────────────────────────────────────


async def test_consecutive_wake_cycles_reuse_cached_hint(labels):
    client = FakeClient([_scheduled_row()])
    repo = _repo(client)
    scheduler = TaskScheduler(repo, OWNER)

    assert await scheduler.run_once(BASE) == 0
    assert await scheduler.run_once(BASE + timedelta(seconds=60)) == 0
    assert await scheduler.run_once(BASE + timedelta(seconds=120)) == 0

    hint_queries = [
        query for query in client.queries
        if query.table_name == "ai_tasks" and query.operation == "select"
    ]
    assert len(hint_queries) == 1
    assert labels.count("scheduler_wake") == 2  # 1 retry-hint read + 1 task-hint read


async def test_cache_expiry_forces_a_fresh_durable_read(labels, clock):
    from backend.ai.database.task_repository import _NEXT_RUN_HINT_CACHE_TTL_SECONDS

    repo = _repo(FakeClient([_scheduled_row()]))

    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    clock[0] += _NEXT_RUN_HINT_CACHE_TTL_SECONDS - 1.0
    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert labels.count("scheduler_wake") == 1

    clock[0] += 2.0
    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert labels.count("scheduler_wake") == 2


async def test_cold_cache_reads_once_and_then_hits(labels):
    repo = _repo(FakeClient([_scheduled_row()]))

    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert labels.count("scheduler_wake") == 1


# ── write-through invalidation ─────────────────────────────────────────────


async def test_creation_invalidates_cached_empty_hint(labels):
    repo = _repo(FakeClient([]))

    assert await repo.next_run_hint_state(OWNER) == (None, True)
    assert labels.count("scheduler_wake") == 1

    created = await repo.create_task(OWNER, task_data(next_run_at=H1))
    assert await repo.next_run_hint_state(OWNER) == (created.next_run_at, True)
    assert labels.count("scheduler_wake") == 2


async def test_schedule_update_invalidates_hint(labels):
    repo = _repo(FakeClient([]))
    task = await repo.create_task(OWNER, task_data(next_run_at=H1))
    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert labels.count("scheduler_wake") == 1

    updated = await repo.update_task(
        OWNER, task.id, task.version,
        {
            "label": "Moved",
            "schedule": {"hour": 9, "minute": 0},
            "next_run_at": H2,
        },
    )
    assert updated is not None
    assert await repo.next_run_hint_state(OWNER) == (H2, True)
    assert labels.count("scheduler_wake") == 2


async def test_pause_resume_and_status_transition_invalidate_hint(labels):
    repo = _repo(FakeClient([]))
    task = await repo.create_task(OWNER, task_data(next_run_at=H1))
    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert labels.count("scheduler_wake") == 1

    paused = await repo.transition_task(OWNER, task.id, "paused", task.version)
    assert paused is not None
    assert await repo.next_run_hint_state(OWNER) == (None, True)
    assert labels.count("scheduler_wake") == 2

    resumed = await repo.update_task(
        OWNER, task.id, paused.version, {"status": "active"}
    )
    assert resumed is not None
    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert labels.count("scheduler_wake") == 3


async def test_deletion_invalidates_hint(labels):
    repo = _repo(FakeClient([]))
    task = await repo.create_task(OWNER, task_data(next_run_at=H1))
    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert labels.count("scheduler_wake") == 1

    deleted = await repo.delete_task(OWNER, task.id, task.version)
    assert deleted.deleted is True
    assert await repo.next_run_hint_state(OWNER) == (None, True)
    assert labels.count("scheduler_wake") == 2


async def test_advance_next_run_invalidates_hint(labels):
    repo = _repo(FakeClient([]))
    task = await repo.create_task(OWNER, task_data(next_run_at=H1))
    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert labels.count("scheduler_wake") == 1

    updated = await repo.advance_next_run(
        OWNER, task.id, task.version, H2
    )
    assert updated is not None
    assert await repo.next_run_hint_state(OWNER) == (H2, True)
    assert labels.count("scheduler_wake") == 2


# ── failed mutations and invalid reads ─────────────────────────────────────


async def test_failed_mutations_do_not_disturb_or_publish_cache(labels):
    client = FakeClient([_scheduled_row()])
    repo = _repo(client)
    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    cached_before = repo._next_run_hint_cache[OWNER]
    assert labels.count("scheduler_wake") == 1

    # Validation failure before any write.
    with pytest.raises(ValueError):
        await repo.create_task(OWNER, task_data(actions=[]))
    assert repo._next_run_hint_cache[OWNER] == cached_before

    # Stale CAS update/advance/delete must not invalidate or publish.
    assert await repo.update_task(OWNER, 7, 99, {"label": "stale"}) is None
    assert await repo.advance_next_run(OWNER, 7, 99, H2) is None
    stale_delete = await repo.delete_task(OWNER, 7, 99)
    assert stale_delete.deleted is False

    assert repo._next_run_hint_cache[OWNER] == cached_before
    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert labels.count("scheduler_wake") == 1


async def test_failed_create_with_failed_fallback_does_not_publish(labels):
    class _FailingFallback(InMemoryTaskRepository):
        async def create_task(self, owner_id, data):
            raise RuntimeError("fallback unavailable")

    client = FakeClient([_scheduled_row()])
    repo = _repo(client, _FailingFallback())
    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert labels.count("scheduler_wake") == 1
    cached_before = repo._next_run_hint_cache[OWNER]

    client.insert_error = RuntimeError("insert refused")
    with pytest.raises(RuntimeError):
        await repo.create_task(OWNER, task_data(next_run_at=H2))

    assert repo._next_run_hint_cache[OWNER] == cached_before
    assert repo._next_run_hint_generation.get(OWNER, 0) == 0


async def test_malformed_hint_is_not_cached(labels):
    repo = _repo(FakeClient([_scheduled_row(next_run_at="not-a-date")]))

    assert await repo.next_run_hint_state(OWNER) == (None, True)
    assert await repo.next_run_hint_state(OWNER) == (None, True)
    assert labels.count("scheduler_wake") == 2
    assert repo._next_run_hint_cache == {}


# ── in-flight race protection ──────────────────────────────────────────────


async def test_in_flight_read_completing_after_mutation_cannot_restore_stale(
    monkeypatch,
):
    import backend.db.client as db_client

    started = asyncio.Event()
    release = asyncio.Event()
    hint_calls = 0

    async def _run_sync(fn, *args, timeout=None, egress_label="", **kwargs):
        nonlocal hint_calls
        if egress_label == "scheduler_wake":
            hint_calls += 1
            if not started.is_set():
                stale = copy.deepcopy(fn())
                started.set()
                await release.wait()
                return stale
        return fn()

    monkeypatch.setattr(db_client, "run_sync_db", _run_sync)
    repo = _repo(FakeClient([_scheduled_row()]))

    read = asyncio.create_task(repo.next_run_hint_state(OWNER))
    await started.wait()
    updated = await repo.advance_next_run(OWNER, 7, 1, H2)
    assert updated is not None
    release.set()

    assert await read == (H1, True)
    assert OWNER not in repo._next_run_hint_cache
    assert await repo.next_run_hint_state(OWNER) == (H2, True)
    assert hint_calls == 2


# ── owner isolation and boundedness ─────────────────────────────────────────


async def test_owner_isolation_cached_hints(labels):
    client = FakeClient([
        _scheduled_row(owner_id=OWNER, id=7, next_run_at=H1.isoformat()),
        _scheduled_row(owner_id=OTHER_OWNER, id=8, next_run_at=H2.isoformat()),
    ])
    repo = _repo(client)

    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert await repo.next_run_hint_state(OTHER_OWNER) == (H2, True)
    assert labels.count("scheduler_wake") == 2

    updated = await repo.advance_next_run(OWNER, 7, 1, H3)
    assert updated is not None

    assert await repo.next_run_hint_state(OTHER_OWNER) == (H2, True)
    assert labels.count("scheduler_wake") == 2, "unrelated owner mutation must not invalidate"
    assert await repo.next_run_hint_state(OWNER) == (H3, True)
    assert labels.count("scheduler_wake") == 3


async def test_owner_isolation_in_flight_read_survives_other_owner_mutation(
    monkeypatch,
):
    import backend.db.client as db_client

    started = asyncio.Event()
    release = asyncio.Event()
    hint_calls = 0

    async def _run_sync(fn, *args, timeout=None, egress_label="", **kwargs):
        nonlocal hint_calls
        if egress_label == "scheduler_wake":
            hint_calls += 1
            if not started.is_set():
                snapshot = copy.deepcopy(fn())
                started.set()
                await release.wait()
                return snapshot
        return fn()

    monkeypatch.setattr(db_client, "run_sync_db", _run_sync)
    client = FakeClient([
        _scheduled_row(owner_id=OWNER, id=7, next_run_at=H1.isoformat()),
        _scheduled_row(owner_id=OTHER_OWNER, id=8, next_run_at=H2.isoformat()),
    ])
    repo = _repo(client)

    read = asyncio.create_task(repo.next_run_hint_state(OTHER_OWNER))
    await started.wait()
    updated = await repo.advance_next_run(OWNER, 7, 1, H3)
    assert updated is not None
    release.set()

    assert await read == (H2, True)
    assert OTHER_OWNER in repo._next_run_hint_cache
    assert await repo.next_run_hint_state(OTHER_OWNER) == (H2, True)
    assert hint_calls == 1


async def test_cache_map_is_bounded(labels):
    from backend.ai.database.task_repository import _NEXT_RUN_HINT_CACHE_MAX_OWNERS

    repo = _repo(FakeClient([]))
    for owner in range(40):
        assert await repo.next_run_hint_state(owner) == (None, True)

    assert len(repo._next_run_hint_cache) == _NEXT_RUN_HINT_CACHE_MAX_OWNERS


# ── cold, repository error and degraded states ──────────────────────────────


async def test_repository_error_is_not_cached_and_stays_unknown(labels):
    client = FakeClient([])
    client.error = RuntimeError("connection refused")
    repo = _repo(client)

    assert await repo.next_run_hint_state(OWNER) == (None, False)
    assert repo._next_run_hint_cache == {}
    assert await repo.next_run_hint_state(OWNER) == (None, False)
    assert labels.count("scheduler_wake") == 2


async def test_degraded_reads_bypass_cache_and_are_not_cached(labels):
    client = FakeClient([_scheduled_row()])
    repo = _repo(client)

    client.error = RuntimeError("connection refused")
    await repo.list_due_tasks(OWNER, BASE, 10)
    assert repo.fallback_active is True

    client.error = None
    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert repo._next_run_hint_cache == {}
    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert labels.count("scheduler_wake") == 3

    # A successful healthy operation clears the degraded state; the next hint
    # may then be cached and reused.
    assert await repo.get_task(OWNER, 7) is not None
    assert repo.fallback_active is False
    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert await repo.next_run_hint_state(OWNER) == (H1, True)
    assert len(repo._next_run_hint_cache) == 1
    assert labels.count("scheduler_wake") == 4
