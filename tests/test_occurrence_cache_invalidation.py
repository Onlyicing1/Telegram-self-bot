"""Focused regressions for membership-aware occurrence cache invalidation.

The retry-hint cache and the waiting-answer negative cache are invalidated
only by occurrence mutations that change the relevant queue membership (or a
parked retry boundary). Each cache has its own per-owner generation counter so
an invalidation of one cache cannot discard an in-flight fill of the other.
These tests use the in-memory Supabase query fake and never touch the network.
"""
from __future__ import annotations

import asyncio
import copy
from datetime import timedelta

import pytest

from backend.ai.database.task_repository import (
    WAITING_ANSWER_STATUS,
    InMemoryTaskRepository,
    SupabaseTaskRepository,
)
from tests.test_p1_bandwidth_optimizations import (
    NOW,
    OWNER,
    _P1Client,
    _occ_payload,
    _occ_row,
    _task_payload,
    _task_row,
)

FUTURE = NOW + timedelta(minutes=5)
DUE = NOW - timedelta(seconds=5)
PENDING_QUESTION = {
    "pending_question": {
        "action": 1,
        "question_chat_id": 1,
        "question_message_id": 2,
        "question_text": "Proceed?",
        "asked_at": NOW.isoformat(),
        "answered": False,
    }
}


def _repo(client, fallback=None):
    return SupabaseTaskRepository(client, fallback or InMemoryTaskRepository())


def _retry_queries(client):
    return [
        query for query in client.queries
        if query["table"] == "ai_task_occurrences"
        and query["op"] == "select"
        and query["selected"] == "retry_at"
    ]


def _waiting_queries(client):
    return [
        query for query in client.queries
        if query["table"] == "ai_task_occurrences"
        and query["op"] == "select"
        and ("status", WAITING_ANSWER_STATUS) in query["filters"]
    ]


async def _warm_empty_caches(repo):
    assert await repo.retry_hint_state(OWNER) == (None, True)
    assert await repo.list_waiting_answer_occurrences(OWNER) == []


@pytest.mark.asyncio
async def test_claimed_lifecycle_and_self_transitions_do_not_invalidate_either_cache():
    client = _P1Client(tasks=[_task_row()], occurrences=[])
    repo = _repo(client)
    await _warm_empty_caches(repo)
    retry_before = len(_retry_queries(client))
    waiting_before = len(_waiting_queries(client))

    created = await repo.create_occurrence(
        OWNER, _occ_payload(7, "c1", status="claimed")
    )
    claimed = await repo.claim_occurrence(OWNER, 7, "c1", occurrence=created)
    assert claimed is not None and claimed.status == "running"
    checkpoint = await repo.transition_occurrence(
        OWNER, 7, "c1", "running", current=claimed,
        result_metadata={"actions": [{"position": 1, "status": "running"}]},
    )
    assert checkpoint is not None and checkpoint.status == "running"
    succeeded = await repo.transition_occurrence(
        OWNER, 7, "c1", "succeeded", current=checkpoint,
        result_metadata={"actions": [{"position": 1, "status": "succeeded"}]},
    )
    assert succeeded is not None and succeeded.status == "succeeded"

    assert len(_retry_queries(client)) == retry_before
    assert len(_waiting_queries(client)) == waiting_before
    assert await repo.retry_hint_state(OWNER) == (None, True)
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert len(_retry_queries(client)) == retry_before
    assert len(_waiting_queries(client)) == waiting_before


@pytest.mark.asyncio
async def test_retry_entry_retry_at_change_and_exit_invalidate_only_retry_cache():
    client = _P1Client(tasks=[_task_row()], occurrences=[])
    repo = _repo(client)
    await _warm_empty_caches(repo)
    retry_before = len(_retry_queries(client))
    waiting_before = len(_waiting_queries(client))

    created = await repo.create_occurrence(
        OWNER, _occ_payload(7, "r1", status="claimed")
    )
    running = await repo.claim_occurrence(OWNER, 7, "r1", occurrence=created)
    assert running is not None and running.status == "running"

    parked = await repo.transition_occurrence(
        OWNER, 7, "r1", "retry_pending", current=running,
        retry_at=FUTURE, attempt=2,
    )
    assert parked is not None and parked.status == "retry_pending"
    assert await repo.retry_hint_state(OWNER) == (FUTURE, True)
    assert len(_retry_queries(client)) == retry_before + 1
    assert len(_waiting_queries(client)) == waiting_before

    same = await repo.transition_occurrence(
        OWNER, 7, "r1", "retry_pending", current=parked,
        retry_at=FUTURE.isoformat(), attempt=2, error_metadata={"note": "same"},
    )
    assert same is not None
    assert await repo.retry_hint_state(OWNER) == (FUTURE, True)
    assert len(_retry_queries(client)) == retry_before + 1, (
        "an unchanged retry_at while remaining retry_pending must keep the hint"
    )

    changed = await repo.transition_occurrence(
        OWNER, 7, "r1", "retry_pending", current=same,
        retry_at=DUE, attempt=3,
    )
    assert changed is not None
    assert await repo.retry_hint_state(OWNER) == (DUE, True)
    assert len(_retry_queries(client)) == retry_before + 2

    claimed = await repo.claim_occurrence(OWNER, 7, "r1", occurrence=changed)
    assert claimed is not None and claimed.status == "running"
    assert await repo.retry_hint_state(OWNER) == (None, True)
    assert len(_retry_queries(client)) == retry_before + 3

    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert len(_waiting_queries(client)) == waiting_before


@pytest.mark.asyncio
async def test_waiting_answer_entry_and_self_transition_only_invalidate_waiting_cache():
    client = _P1Client(tasks=[_task_row()], occurrences=[])
    repo = _repo(client)
    await _warm_empty_caches(repo)
    retry_before = len(_retry_queries(client))
    waiting_before = len(_waiting_queries(client))

    created = await repo.create_occurrence(
        OWNER, _occ_payload(7, "q1", status="claimed")
    )
    running = await repo.claim_occurrence(OWNER, 7, "q1", occurrence=created)
    parked = await repo.transition_occurrence(
        OWNER, 7, "q1", WAITING_ANSWER_STATUS, current=running,
        result_metadata=PENDING_QUESTION,
    )
    assert parked is not None and parked.status == WAITING_ANSWER_STATUS

    assert [row.occurrence_key for row in await repo.list_waiting_answer_occurrences(OWNER)] == ["q1"]
    assert len(_waiting_queries(client)) == waiting_before + 1
    assert await repo.retry_hint_state(OWNER) == (None, True)
    assert len(_retry_queries(client)) == retry_before

    waiting_generation = repo._waiting_answer_generation.get(OWNER, 0)
    retry_generation = repo._retry_hint_generation.get(OWNER, 0)
    unchanged = await repo.transition_occurrence(
        OWNER, 7, "q1", WAITING_ANSWER_STATUS, current=parked,
        result_metadata=PENDING_QUESTION,
    )
    assert unchanged is not None
    assert repo._waiting_answer_generation.get(OWNER, 0) == waiting_generation
    assert repo._retry_hint_generation.get(OWNER, 0) == retry_generation


@pytest.mark.asyncio
async def test_resume_waiting_answer_invalidates_both_caches_and_duplicate_cas_none():
    client = _P1Client(tasks=[_task_row()], occurrences=[])
    repo = _repo(client)
    await _warm_empty_caches(repo)
    retry_before = len(_retry_queries(client))
    waiting_before = len(_waiting_queries(client))

    await repo.create_occurrence(
        OWNER,
        _occ_payload(
            7, "ask", status=WAITING_ANSWER_STATUS,
            result_metadata=PENDING_QUESTION,
        ),
    )
    assert await repo.retry_hint_state(OWNER) == (None, True)
    assert len(_retry_queries(client)) == retry_before, (
        "entering waiting_answer must not invalidate the retry cache"
    )
    assert [row.occurrence_key for row in await repo.list_waiting_answer_occurrences(OWNER)] == ["ask"]
    assert len(_waiting_queries(client)) == waiting_before + 1

    resumed = await repo.resume_waiting_for_answer(
        OWNER, 7, "ask", answer="yes",
        answer_metadata={"pending_answer": "yes"},
    )
    assert resumed is not None and resumed.status == "retry_pending"

    retry_after, known = await repo.retry_hint_state(OWNER)
    assert known is True and retry_after is not None
    assert len(_retry_queries(client)) == retry_before + 1
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert len(_waiting_queries(client)) == waiting_before + 2

    retry_count = len(_retry_queries(client))
    waiting_count = len(_waiting_queries(client))
    assert await repo.retry_hint_state(OWNER) == (retry_after, True)
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert len(_retry_queries(client)) == retry_count
    assert len(_waiting_queries(client)) == waiting_count

    # A duplicate reply loses the CAS and returns None: no membership change.
    retry_generation = repo._retry_hint_generation.get(OWNER, 0)
    waiting_generation = repo._waiting_answer_generation.get(OWNER, 0)
    assert await repo.resume_waiting_for_answer(
        OWNER, 7, "ask", answer="again",
        answer_metadata={"pending_answer": "again"},
    ) is None
    assert repo._retry_hint_generation.get(OWNER, 0) == retry_generation
    assert repo._waiting_answer_generation.get(OWNER, 0) == waiting_generation


@pytest.mark.asyncio
async def test_create_occurrence_invalidates_only_the_queue_it_joins():
    client = _P1Client(tasks=[_task_row()], occurrences=[])
    repo = _repo(client)
    await _warm_empty_caches(repo)
    retry_before = len(_retry_queries(client))
    waiting_before = len(_waiting_queries(client))

    await repo.create_occurrence(OWNER, _occ_payload(7, "c1", status="claimed"))
    assert await repo.retry_hint_state(OWNER) == (None, True)
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert len(_retry_queries(client)) == retry_before
    assert len(_waiting_queries(client)) == waiting_before

    await repo.create_occurrence(
        OWNER,
        _occ_payload(7, "r1", status="retry_pending", retry_at=FUTURE, attempt=2),
    )
    assert await repo.retry_hint_state(OWNER) == (FUTURE, True)
    assert len(_retry_queries(client)) == retry_before + 1
    assert len(_waiting_queries(client)) == waiting_before, (
        "entering retry_pending must not invalidate the waiting cache"
    )

    await repo.create_occurrence(
        OWNER,
        _occ_payload(
            7, "q1", status=WAITING_ANSWER_STATUS,
            result_metadata=PENDING_QUESTION,
        ),
    )
    assert await repo.retry_hint_state(OWNER) == (FUTURE, True)
    assert len(_retry_queries(client)) == retry_before + 1
    assert [row.occurrence_key for row in await repo.list_waiting_answer_occurrences(OWNER)] == ["q1"]
    assert len(_waiting_queries(client)) == waiting_before + 1


@pytest.mark.asyncio
async def test_validation_failure_and_stale_cas_do_not_invalidate_caches():
    client = _P1Client(
        tasks=[_task_row()],
        occurrences=[_occ_row(status="running")],
    )
    repo = _repo(client)
    await _warm_empty_caches(repo)
    retry_before = len(_retry_queries(client))
    waiting_before = len(_waiting_queries(client))

    with pytest.raises(ValueError):
        await repo.transition_occurrence(OWNER, 7, "k1", "claimed")
    with pytest.raises(ValueError):
        await repo.create_occurrence(
            OWNER, _occ_payload(7, "bad", status=WAITING_ANSWER_STATUS)
        )

    running = await repo.get_occurrence(OWNER, 7, "k1")
    stale_current = copy.deepcopy(running)
    stale_current.status = "claimed"
    assert await repo.transition_occurrence(
        OWNER, 7, "k1", "running", current=stale_current,
        result_metadata={"stale": True},
    ) is None

    assert await repo.retry_hint_state(OWNER) == (None, True)
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert len(_retry_queries(client)) == retry_before
    assert len(_waiting_queries(client)) == waiting_before


@pytest.mark.asyncio
async def test_failed_reads_are_not_cached_and_do_not_spoil_the_other_cache():
    client = _P1Client(tasks=[_task_row()], occurrences=[])
    repo = _repo(client)
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    waiting_before = len(_waiting_queries(client))

    client.error = RuntimeError("database unavailable")
    assert await repo.retry_hint_state(OWNER) == (None, False)
    assert OWNER not in repo._retry_hint_cache
    assert OWNER in repo._waiting_answer_empty_until
    client.error = None

    assert await repo.retry_hint_state(OWNER) == (None, True)
    assert await repo.retry_hint_state(OWNER) == (None, True)
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert len(_waiting_queries(client)) == waiting_before

    client_retry = _P1Client(tasks=[_task_row()], occurrences=[])
    repo_retry = _repo(client_retry)
    assert await repo_retry.retry_hint_state(OWNER) == (None, True)
    retry_before = len(_retry_queries(client_retry))

    client_retry.error = RuntimeError("database unavailable")
    assert await repo_retry.list_waiting_answer_occurrences(OWNER) == []
    assert OWNER not in repo_retry._waiting_answer_empty_until
    client_retry.error = None
    assert await repo_retry.get_task(OWNER, 7) is not None
    assert await repo_retry.retry_hint_state(OWNER) == (None, True)
    assert len(_retry_queries(client_retry)) == retry_before


@pytest.mark.asyncio
async def test_failed_membership_write_invalidates_only_the_affected_cache():
    fallback = InMemoryTaskRepository(id_floor=6)
    task = await fallback.create_task(OWNER, _task_payload())
    await fallback.create_occurrence(
        OWNER,
        _occ_payload(task.id, "r1", status="retry_pending", retry_at=FUTURE, attempt=2),
        task=task,
    )
    client = _P1Client(
        tasks=[_task_row()],
        occurrences=[_occ_row(occurrence_key="r1", status="retry_pending", retry_at=FUTURE.isoformat(), attempt=2)],
    )
    repo = _repo(client, fallback)
    assert await repo.retry_hint_state(OWNER) == (FUTURE, True)
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    current = await repo.get_occurrence(OWNER, 7, "r1")
    assert OWNER in repo._retry_hint_cache
    assert OWNER in repo._waiting_answer_empty_until

    client.error = RuntimeError("write transport failed")
    moved = await repo.transition_occurrence(
        OWNER, 7, "r1", "running", current=current
    )
    assert moved is not None and moved.status == "running"
    assert repo.fallback_active is True
    assert OWNER not in repo._retry_hint_cache
    assert OWNER in repo._waiting_answer_empty_until
    assert repo._retry_hint_generation.get(OWNER, 0) > 0
    assert repo._waiting_answer_generation.get(OWNER, 0) == 0


@pytest.mark.asyncio
async def test_failed_non_membership_write_keeps_both_caches():
    fallback = InMemoryTaskRepository(id_floor=6)
    task = await fallback.create_task(OWNER, _task_payload())
    await fallback.create_occurrence(
        OWNER, _occ_payload(task.id, "k1", status="running"), task=task
    )
    client = _P1Client(
        tasks=[_task_row()],
        occurrences=[_occ_row(occurrence_key="k1", status="running")],
    )
    repo = _repo(client, fallback)
    await _warm_empty_caches(repo)
    current = await repo.get_occurrence(OWNER, 7, "k1")
    retry_generation = repo._retry_hint_generation.get(OWNER, 0)
    waiting_generation = repo._waiting_answer_generation.get(OWNER, 0)

    client.error = RuntimeError("write transport failed")
    moved = await repo.transition_occurrence(
        OWNER, 7, "k1", "succeeded", current=current,
        result_metadata={"done": True},
    )
    assert moved is not None and moved.status == "succeeded"
    assert repo.fallback_active is True
    assert OWNER in repo._retry_hint_cache
    assert OWNER in repo._waiting_answer_empty_until
    assert repo._retry_hint_generation.get(OWNER, 0) == retry_generation
    assert repo._waiting_answer_generation.get(OWNER, 0) == waiting_generation


@pytest.mark.asyncio
async def test_due_retry_query_invalidates_retry_hint_only():
    client = _P1Client(tasks=[_task_row()], occurrences=[])
    repo = _repo(client)
    await _warm_empty_caches(repo)

    assert await repo.list_due_retry_occurrences(OWNER, NOW, 10) == []
    assert OWNER not in repo._retry_hint_cache
    assert OWNER in repo._waiting_answer_empty_until
    assert repo._retry_hint_generation.get(OWNER, 0) > 0
    assert repo._waiting_answer_generation.get(OWNER, 0) == 0


@pytest.mark.asyncio
async def test_delete_task_invalidates_both_caches_and_stale_delete_keeps_them():
    client = _P1Client(
        tasks=[_task_row()],
        occurrences=[
            _occ_row(occurrence_key="r1", status="retry_pending", retry_at=FUTURE.isoformat(), attempt=2),
        ],
    )
    repo = _repo(client)
    assert await repo.retry_hint_state(OWNER) == (FUTURE, True)
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    retry_before = len(_retry_queries(client))
    waiting_before = len(_waiting_queries(client))

    stale = await repo.delete_task(OWNER, 7, 99)
    assert stale.deleted is False
    assert await repo.retry_hint_state(OWNER) == (FUTURE, True)
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert len(_retry_queries(client)) == retry_before
    assert len(_waiting_queries(client)) == waiting_before

    deleted = await repo.delete_task(OWNER, 7, 1)
    assert deleted.deleted is True
    assert OWNER not in repo._retry_hint_cache
    assert OWNER not in repo._waiting_answer_empty_until
    assert repo._retry_hint_generation.get(OWNER, 0) > 0
    assert repo._waiting_answer_generation.get(OWNER, 0) > 0
    assert await repo.retry_hint_state(OWNER) == (None, True)
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert len(_retry_queries(client)) == retry_before + 1
    assert len(_waiting_queries(client)) == waiting_before + 1


@pytest.mark.asyncio
async def test_delete_task_fallback_invalidates_both_caches():
    fallback = InMemoryTaskRepository(id_floor=6)
    task = await fallback.create_task(OWNER, _task_payload())
    await fallback.create_occurrence(
        OWNER,
        _occ_payload(task.id, "r1", status="retry_pending", retry_at=FUTURE, attempt=2),
        task=task,
    )
    client = _P1Client(
        tasks=[_task_row()],
        occurrences=[
            _occ_row(occurrence_key="r1", status="retry_pending", retry_at=FUTURE.isoformat(), attempt=2),
        ],
    )
    repo = _repo(client, fallback)
    assert await repo.retry_hint_state(OWNER) == (FUTURE, True)
    assert await repo.list_waiting_answer_occurrences(OWNER) == []

    client.error = RuntimeError("delete transport failed")
    deleted = await repo.delete_task(OWNER, 7, 1)
    assert deleted.deleted is True
    assert deleted.durable is False
    assert OWNER not in repo._retry_hint_cache
    assert OWNER not in repo._waiting_answer_empty_until
    assert repo._retry_hint_generation.get(OWNER, 0) > 0
    assert repo._waiting_answer_generation.get(OWNER, 0) > 0


@pytest.mark.asyncio
async def test_waiting_invalidation_does_not_discard_in_flight_retry_hint_fill(monkeypatch):
    import backend.db.client as db_client

    started = asyncio.Event()
    release = asyncio.Event()

    async def _run_sync(fn, *args, timeout=None, egress_label="", **kwargs):
        if egress_label == "scheduler_wake" and not started.is_set():
            stale = copy.deepcopy(fn())
            started.set()
            await release.wait()
            return stale
        return fn()

    monkeypatch.setattr(db_client, "run_sync_db", _run_sync)
    client = _P1Client(tasks=[_task_row()], occurrences=[])
    repo = _repo(client)

    read = asyncio.create_task(repo.retry_hint_state(OWNER))
    await started.wait()
    await repo.create_occurrence(
        OWNER,
        _occ_payload(
            7, "q1", status=WAITING_ANSWER_STATUS,
            result_metadata=PENDING_QUESTION,
        ),
    )
    release.set()

    assert await read == (None, True)
    assert OWNER in repo._retry_hint_cache
    assert repo._retry_hint_generation.get(OWNER, 0) == 0
    assert repo._waiting_answer_generation.get(OWNER, 0) > 0
    assert await repo.retry_hint_state(OWNER) == (None, True)
    assert len(_retry_queries(client)) == 1


@pytest.mark.asyncio
async def test_retry_invalidation_does_not_discard_in_flight_waiting_answer_fill(monkeypatch):
    import backend.db.client as db_client

    started = asyncio.Event()
    release = asyncio.Event()

    async def _run_sync(fn, *args, timeout=None, egress_label="", **kwargs):
        if egress_label == "" and not started.is_set():
            stale = copy.deepcopy(fn())
            started.set()
            await release.wait()
            return stale
        return fn()

    monkeypatch.setattr(db_client, "run_sync_db", _run_sync)
    client = _P1Client(tasks=[_task_row()], occurrences=[])
    repo = _repo(client)
    assert await repo.retry_hint_state(OWNER) == (None, True)

    read = asyncio.create_task(repo.list_waiting_answer_occurrences(OWNER))
    await started.wait()
    await repo.create_occurrence(
        OWNER,
        _occ_payload(7, "r1", status="retry_pending", retry_at=FUTURE, attempt=2),
    )
    release.set()

    assert await read == []
    assert OWNER in repo._waiting_answer_empty_until
    assert repo._retry_hint_generation.get(OWNER, 0) > 0
    assert repo._waiting_answer_generation.get(OWNER, 0) == 0
    assert OWNER not in repo._retry_hint_cache
    waiting_before = len(_waiting_queries(client))
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert len(_waiting_queries(client)) == waiting_before


@pytest.mark.asyncio
async def test_in_flight_retry_hint_fill_is_discarded_by_retry_entry(monkeypatch):
    import backend.db.client as db_client

    started = asyncio.Event()
    release = asyncio.Event()

    async def _run_sync(fn, *args, timeout=None, egress_label="", **kwargs):
        if egress_label == "scheduler_wake" and not started.is_set():
            stale = copy.deepcopy(fn())
            started.set()
            await release.wait()
            return stale
        return fn()

    monkeypatch.setattr(db_client, "run_sync_db", _run_sync)
    client = _P1Client(tasks=[_task_row()], occurrences=[])
    repo = _repo(client)

    read = asyncio.create_task(repo.retry_hint_state(OWNER))
    await started.wait()
    await repo.create_occurrence(
        OWNER,
        _occ_payload(7, "r1", status="retry_pending", retry_at=FUTURE, attempt=2),
    )
    release.set()

    assert await read == (None, True)
    assert OWNER not in repo._retry_hint_cache
    assert await repo.retry_hint_state(OWNER) == (FUTURE, True)
    assert len(_retry_queries(client)) == 2


@pytest.mark.asyncio
async def test_in_flight_waiting_answer_fill_is_discarded_by_waiting_entry(monkeypatch):
    import backend.db.client as db_client

    started = asyncio.Event()
    release = asyncio.Event()

    async def _run_sync(fn, *args, timeout=None, egress_label="", **kwargs):
        if egress_label == "" and not started.is_set():
            stale = copy.deepcopy(fn())
            started.set()
            await release.wait()
            return stale
        return fn()

    monkeypatch.setattr(db_client, "run_sync_db", _run_sync)
    client = _P1Client(tasks=[_task_row()], occurrences=[])
    repo = _repo(client)

    read = asyncio.create_task(repo.list_waiting_answer_occurrences(OWNER))
    await started.wait()
    await repo.create_occurrence(
        OWNER,
        _occ_payload(
            7, "q1", status=WAITING_ANSWER_STATUS,
            result_metadata=PENDING_QUESTION,
        ),
    )
    release.set()

    assert await read == []
    assert OWNER not in repo._waiting_answer_empty_until
    assert [row.occurrence_key for row in await repo.list_waiting_answer_occurrences(OWNER)] == ["q1"]
    assert len(_waiting_queries(client)) == 2


@pytest.mark.asyncio
async def test_concurrent_retry_and_waiting_fills_both_cache_independently(monkeypatch):
    import backend.db.client as db_client

    retry_started = asyncio.Event()
    waiting_started = asyncio.Event()
    release = asyncio.Event()

    async def _run_sync(fn, *args, timeout=None, egress_label="", **kwargs):
        if egress_label == "scheduler_wake" and not retry_started.is_set():
            stale = copy.deepcopy(fn())
            retry_started.set()
            await release.wait()
            return stale
        if egress_label == "" and not waiting_started.is_set():
            stale = copy.deepcopy(fn())
            waiting_started.set()
            await release.wait()
            return stale
        return fn()

    monkeypatch.setattr(db_client, "run_sync_db", _run_sync)
    client = _P1Client(tasks=[_task_row()], occurrences=[])
    repo = _repo(client)

    retry_read = asyncio.create_task(repo.retry_hint_state(OWNER))
    waiting_read = asyncio.create_task(repo.list_waiting_answer_occurrences(OWNER))
    await asyncio.gather(retry_started.wait(), waiting_started.wait())
    release.set()

    assert await retry_read == (None, True)
    assert await waiting_read == []
    assert OWNER in repo._retry_hint_cache
    assert OWNER in repo._waiting_answer_empty_until
    assert len(_retry_queries(client)) == 1
    waiting_before = len(_waiting_queries(client))
    assert await repo.retry_hint_state(OWNER) == (None, True)
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert len(_retry_queries(client)) == 1
    assert len(_waiting_queries(client)) == waiting_before
