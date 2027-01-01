"""Owner-scoped negative event-task cache — request counts and correctness.

The durable ``ai_tasks`` event-task query is the one PostgREST request every
incoming Telegram message used to issue. A CONFIRMED HEALTHY empty answer is
now cached per owner for a bounded monotonic TTL; every successful mutation
that can change the active event-task set invalidates it write-through.

Contract under test (repository boundary, real ``SupabaseTaskRepository``):

- repeated events with no active event task issue ONE ``task_event_query`` per
  TTL window, not one per event;
- a non-empty answer is never cached (no positive snapshot);
- creation, schedule-type change, pause/resume and deletion are visible on the
  next event without waiting for the TTL;
- failed mutations do not disturb a valid negative entry;
- a stale in-flight empty read cannot overwrite a newer invalidation;
- owners never share entries, the map is bounded, and an expired entry forces
  a fresh durable read;
- the local-resource cooldown and genuine store failures keep their existing
  behaviour and classification.

No live Supabase, no sleeps: the clock and the transport are deterministic.
"""
from __future__ import annotations

import asyncio
import types

import pytest

from backend.ai.database.task_repository import (
    FALLBACK_REASON_UNAVAILABLE,
    InMemoryTaskRepository,
    SupabaseTaskRepository,
)
from backend.ai.task_event_dispatcher import TaskEventDispatcher
from tests.test_task_fallback_classification import _unreachable_transport_error
from tests.test_task_repository import FakeClient, task_data

pytestmark = pytest.mark.asyncio

OWNER = 10
OTHER_OWNER = 11
CHAT = -100123


def event_task_data(**overrides):
    data = task_data(
        schedule_type="event",
        schedule={
            "trigger": {
                "type": "telegram_message",
                "sender_id": 42,
                "sender_name": "John",
                "chat_id": CHAT,
                "chat_title": "Work",
                "contains": [],
                "direction": "incoming",
            },
            "scope_chat_id": CHAT,
        },
        next_run_at=None,
    )
    data.update(overrides)
    return data


def _repo(client) -> SupabaseTaskRepository:
    return SupabaseTaskRepository(client, InMemoryTaskRepository())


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


# ── request counts ─────────────────────────────────────────────────────────


async def test_repeated_events_without_event_tasks_issue_one_query(labels):
    repo = _repo(FakeClient([]))

    for _ in range(6):
        assert await repo.list_event_tasks(OWNER, 20) == []

    assert labels.count("task_event_query") == 1


async def test_expired_entry_forces_a_fresh_durable_query(labels, clock):
    from backend.ai.database.task_repository import _EVENT_EMPTY_CACHE_TTL_SECONDS

    repo = _repo(FakeClient([]))

    assert await repo.list_event_tasks(OWNER, 20) == []
    clock[0] += _EVENT_EMPTY_CACHE_TTL_SECONDS - 1.0
    assert await repo.list_event_tasks(OWNER, 20) == []
    assert labels.count("task_event_query") == 1

    clock[0] += 2.0  # past the bounded TTL
    assert await repo.list_event_tasks(OWNER, 20) == []
    assert labels.count("task_event_query") == 2


async def test_a_non_empty_answer_is_never_cached(labels):
    repo = _repo(FakeClient([dict(event_task_data(), id=7, owner_id=OWNER,
                                  status="active", version=1)]))

    assert len(await repo.list_event_tasks(OWNER, 20)) == 1
    assert len(await repo.list_event_tasks(OWNER, 20)) == 1
    assert labels.count("task_event_query") == 2
    assert repo._event_empty_until == {}


async def test_dispatcher_stops_querying_during_the_negative_window(labels):
    repo = _repo(FakeClient([]))
    dispatcher = TaskEventDispatcher(repo, OWNER)

    for message_id in range(1, 6):
        assert await dispatcher.handle_event(
            {"chat_id": CHAT, "message_id": message_id, "text": "hi"}
        ) == 0

    assert labels.count("task_event_query") == 1


async def test_owners_never_share_a_negative_entry(labels):
    repo = _repo(FakeClient([]))

    assert await repo.list_event_tasks(OWNER, 20) == []
    created = await repo.create_task(OTHER_OWNER, event_task_data())

    assert [t.id for t in await repo.list_event_tasks(OTHER_OWNER, 20)] == [created.id]
    assert await repo.list_event_tasks(OWNER, 20) == []
    # OWNER's second call was served from its own entry, not re-queried.
    assert labels.count("task_event_query") == 2


async def test_the_cache_map_is_bounded(labels):
    repo = _repo(FakeClient([]))

    for owner in range(40):
        assert await repo.list_event_tasks(owner, 20) == []

    assert len(repo._event_empty_until) == 32


# ── write-through invalidation ─────────────────────────────────────────────


async def test_creation_is_visible_on_the_next_event(labels):
    repo = _repo(FakeClient([]))
    assert await repo.list_event_tasks(OWNER, 20) == []

    created = await repo.create_task(OWNER, event_task_data())

    assert [t.id for t in await repo.list_event_tasks(OWNER, 20)] == [created.id]
    assert labels.count("task_event_query") == 2


async def test_pause_and_resume_take_effect_immediately(labels):
    repo = _repo(FakeClient([]))
    task = await repo.create_task(OWNER, event_task_data())

    paused = await repo.update_task(
        OWNER, task.id, task.version, {"status": "paused"}
    )
    assert paused is not None
    assert await repo.list_event_tasks(OWNER, 20) == []
    queued_queries = labels.count("task_event_query")

    resumed = await repo.update_task(
        OWNER, task.id, paused.version, {"status": "active"}
    )
    assert resumed is not None
    assert [t.id for t in await repo.list_event_tasks(OWNER, 20)] == [task.id]
    assert labels.count("task_event_query") == queued_queries + 1


async def test_schedule_change_away_from_event_and_back(labels):
    repo = _repo(FakeClient([]))
    task = await repo.create_task(OWNER, event_task_data())

    daily = await repo.update_task(
        OWNER, task.id, task.version,
        {"schedule_type": "daily", "schedule": {"hour": 8, "minute": 0}},
    )
    assert daily is not None
    assert await repo.list_event_tasks(OWNER, 20) == []

    back = await repo.update_task(
        OWNER, task.id, daily.version,
        {"schedule_type": "event", "schedule": event_task_data()["schedule"]},
    )
    assert back is not None
    assert [t.id for t in await repo.list_event_tasks(OWNER, 20)] == [task.id]


async def test_deletion_stops_eligibility_and_invalidates(labels):
    repo = _repo(FakeClient([]))
    task = await repo.create_task(OWNER, event_task_data())
    assert [t.id for t in await repo.list_event_tasks(OWNER, 20)] == [task.id]

    deleted = await repo.delete_task(OWNER, task.id, task.version)
    assert deleted.deleted is True
    assert await repo.list_event_tasks(OWNER, 20) == []


# ── failures and concurrency ───────────────────────────────────────────────


async def test_a_failed_mutation_keeps_the_valid_negative_entry(labels):
    repo = _repo(FakeClient([]))
    assert await repo.list_event_tasks(OWNER, 20) == []
    assert labels.count("task_event_query") == 1

    # Validation fails before any write: the entry must survive untouched.
    with pytest.raises(ValueError):
        await repo.create_task(OWNER, event_task_data(actions=[]))
    assert await repo.list_event_tasks(OWNER, 20) == []
    assert labels.count("task_event_query") == 1

    # A successful non-event creation invalidates; the empty answer is cached
    # again, and a STALE delete (a failed CAS that writes nothing) must not
    # invalidate it a second time.
    task = await repo.create_task(OWNER, task_data())
    assert await repo.list_event_tasks(OWNER, 20) == []
    assert labels.count("task_event_query") == 2
    stale = await repo.delete_task(OWNER, task.id, 99)
    assert stale.deleted is False
    assert await repo.list_event_tasks(OWNER, 20) == []
    assert labels.count("task_event_query") == 2, "a failed CAS must not invalidate"


async def test_concurrent_empty_read_and_creation_never_cache_the_stale_empty(
    monkeypatch,
):
    import backend.db.client as db_client

    started = asyncio.Event()
    release = asyncio.Event()

    async def _run_sync(fn, *args, timeout=None, egress_label="", **kwargs):
        if egress_label == "task_event_query" and not started.is_set():
            stale = fn()  # snapshot taken before the mutation commits
            started.set()
            await release.wait()
            return stale
        return fn()

    monkeypatch.setattr(db_client, "run_sync_db", _run_sync)
    repo = _repo(FakeClient([]))

    read = asyncio.create_task(repo.list_event_tasks(OWNER, 20))
    await started.wait()
    created = await repo.create_task(OWNER, event_task_data())
    release.set()

    assert await read == []
    assert repo._event_empty_until.get(OWNER) is None
    assert [t.id for t in await repo.list_event_tasks(OWNER, 20)] == [created.id]


async def test_genuine_store_failure_is_not_cached_and_stays_observable(
    labels, clock
):
    client = FakeClient([], error=_unreachable_transport_error())
    repo = _repo(client)

    assert await repo.list_event_tasks(OWNER, 20) == []
    assert repo.fallback_reason == FALLBACK_REASON_UNAVAILABLE
    assert repo._event_empty_until == {}

    assert await repo.list_event_tasks(OWNER, 20) == []
    assert labels.count("task_event_query") == 2, "store failures keep being attempted"
