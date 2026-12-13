"""Supabase egress-quota restriction — the breaker, its boundaries, request counts.

Production shape (2026-12-02 22:04 → 2026-12-03 00:29 UTC): Supabase answered
``exceed_egress_quota`` and the application still issued one ``task_event_query``
per incoming Telegram message — 58,423 attempts, 58,298 failed — plus 449
``scheduler_wake`` attempts and 403 unlabeled PostgREST requests that failed the
same way. The existing negative event-task cache could not help, because it is
only filled by a CONFIRMED HEALTHY empty result and is not consulted while the
repository is degraded.

These tests drive the real ``SupabaseTaskRepository`` (with its existing
in-memory fallback), the real ``run_sync_db`` dispatch, the real
``TaskEventDispatcher`` and the real shared ``HTTP1Session.send`` hook. The
transport is a counter, the clock is a list, and nothing waits or touches
Supabase.
"""
from __future__ import annotations

import asyncio
import logging
import types

import httpx
import pytest
from postgrest.exceptions import APIError

from backend.ai.database.task_repository import (
    FALLBACK_REASON_LOCAL_RESOURCE,
    FALLBACK_REASON_RESTRICTED,
    FALLBACK_REASON_UNAVAILABLE,
    InMemoryTaskRepository,
    SupabaseTaskRepository,
)
from backend.ai.task_event_dispatcher import TaskEventDispatcher
from backend.db import restriction
from backend.db.restriction import SupabaseRestricted
from tests.test_task_event_negative_cache import CHAT, OWNER, event_task_data

RESTRICTION_MESSAGE = (
    "Service for this project is restricted due to the following violations: "
    "exceed_egress_quota. The project owner must upgrade their plan or remove "
    "spend caps to restore service."
)


def quota_error() -> APIError:
    """The provider's explicit restriction, in the shape postgrest raises."""
    return APIError({"message": RESTRICTION_MESSAGE})


def event_row(**overrides):
    row = dict(event_task_data(), id=7, owner_id=OWNER, status="active", version=1)
    row.update(overrides)
    return row


class _Result:
    def __init__(self, rows) -> None:
        self.data = list(rows)


class _Query:
    def __init__(self, client) -> None:
        self._client = client

    def select(self, *args, **kwargs): return self
    def eq(self, *args, **kwargs): return self
    def neq(self, *args, **kwargs): return self
    def order(self, *args, **kwargs): return self
    def limit(self, *args, **kwargs): return self
    def maybe_single(self): return self
    def insert(self, *args, **kwargs): return self
    def update(self, *args, **kwargs): return self
    def delete(self, *args, **kwargs): return self

    def execute(self):
        if self._client.error is not None:
            raise self._client.error
        return _Result(self._client.rows)


class _CountingClient:
    """Counts every PostgREST call the repository actually attempts."""

    def __init__(self, error=None, rows=()) -> None:
        self.error = error
        self.rows = list(rows)
        self.requests = 0

    def table(self, name):
        self.requests += 1
        return _Query(self)


def _repo(client) -> SupabaseTaskRepository:
    return SupabaseTaskRepository(client, InMemoryTaskRepository())


@pytest.fixture()
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(
        restriction, "time", types.SimpleNamespace(monotonic=lambda: now[0])
    )
    return now


# ── detection is explicit and narrow ───────────────────────────────────────


def test_only_the_providers_own_marker_is_a_restriction():
    assert restriction.is_restriction(quota_error()) is True

    wrapped = RuntimeError("task event query failed")
    wrapped.__cause__ = quota_error()
    assert restriction.is_restriction(wrapped) is True

    # Ordinary failure classes are never a restriction.
    assert restriction.is_restriction(httpx.ConnectError("connection refused")) is False
    assert restriction.is_restriction(httpx.ReadTimeout("timed out")) is False
    assert restriction.is_restriction(httpx.ConnectTimeout("connect timed out")) is False
    assert restriction.is_restriction(
        APIError({"message": "permission denied for table ai_tasks", "code": "42501"})
    ) is False
    assert restriction.is_restriction(
        APIError({"message": "JWT expired", "code": "PGRST301"})
    ) is False
    assert restriction.is_restriction(
        APIError({"message": "permission denied", "code": "42501"})
    ) is False
    assert restriction.is_restriction(RuntimeError("database unavailable")) is False
    assert restriction.is_restriction(SupabaseRestricted(5.0)) is False
    assert restriction.is_restriction(None) is False


# ── the storm ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_repeated_events_after_a_quota_restriction_issue_one_request(caplog):
    client = _CountingClient(error=quota_error())
    repo = _repo(client)
    dispatcher = TaskEventDispatcher(repo, OWNER)

    with caplog.at_level(logging.WARNING):
        for message_id in range(1, 26):
            assert await dispatcher.handle_event(
                {"chat_id": CHAT, "message_id": message_id, "text": "hi"}
            ) == 0

    assert client.requests == 1, "one attempt, never one per incoming message"
    assert repo.fallback_active is True
    assert repo.fallback_reason == FALLBACK_REASON_RESTRICTED
    # A refused lookup is NEVER a durable empty answer.
    assert repo._event_empty_until == {}
    warnings = [
        record for record in caplog.records
        if "event task query failed" in record.getMessage()
    ]
    assert len(warnings) == 1, "the restriction is reported once per episode"


@pytest.mark.asyncio
async def test_concurrent_events_are_bounded_by_the_dispatch_pool():
    import backend.db.client as db_client

    client = _CountingClient(error=quota_error())
    repo = _repo(client)

    results = await asyncio.gather(
        *[repo.list_event_tasks(OWNER, 20) for _ in range(30)]
    )
    assert all(result == [] for result in results)
    assert 1 <= client.requests <= db_client._DB_MAX_WORKERS

    settled = client.requests
    again = await asyncio.gather(
        *[repo.list_event_tasks(OWNER, 20) for _ in range(30)]
    )
    assert all(result == [] for result in again)
    assert client.requests == settled, "no later caller reaches the transport"


@pytest.mark.asyncio
async def test_the_scheduler_and_task_reads_share_the_same_boundary():
    from datetime import datetime, timezone

    client = _CountingClient(error=quota_error())
    repo = _repo(client)

    assert await repo.list_event_tasks(OWNER, 20) == []
    restricted_at = client.requests

    await repo.list_due_tasks(OWNER, datetime.now(timezone.utc), 10)
    await repo.next_run_hint(OWNER)
    await repo.list_tasks(OWNER)
    await repo.list_event_tasks(OWNER, 20)

    assert client.requests == restricted_at


@pytest.mark.asyncio
async def test_the_shared_dispatch_refuses_before_a_worker_is_used():
    from backend.db.client import run_sync_db

    client = _CountingClient(error=quota_error())
    repo = _repo(client)
    assert await repo.list_event_tasks(OWNER, 20) == []

    ran: list[int] = []
    with pytest.raises(SupabaseRestricted):
        await run_sync_db(lambda: ran.append(1))
    assert ran == [], "a refused call never reaches the worker function"


# ── the shared HTTP transport (callers that use asyncio.to_thread) ─────────


def test_the_shared_transport_detects_and_suppresses(monkeypatch):
    from backend.db import transport

    sent: list[str] = []
    responses = [
        httpx.Response(540, json={"message": RESTRICTION_MESSAGE}),
        httpx.Response(200, json=[]),
    ]

    def _send(self, request, **kwargs):
        sent.append(str(request.url))
        return responses.pop(0)

    monkeypatch.setattr(httpx.Client, "send", _send)
    client = transport.HTTP1Session(base_url="https://project.supabase.co/rest/v1")
    request = httpx.Request("GET", "https://project.supabase.co/rest/v1/ai_tasks")

    first = client.send(request)
    assert first.status_code == 540
    assert restriction.is_restricted() is True

    with pytest.raises(SupabaseRestricted):
        client.send(request)
    assert len(sent) == 1, "the restricted request never reached the transport"


def test_a_normal_response_from_the_transport_clears_the_restriction(clock, monkeypatch):
    from backend.db import transport

    sent: list[str] = []

    def _send(self, request, **kwargs):
        sent.append(str(request.url))
        return httpx.Response(200, json=[])

    monkeypatch.setattr(httpx.Client, "send", _send)
    restriction.note_restriction()
    clock[0] += restriction.BASE_COOLDOWN_SECONDS + 1

    client = transport.HTTP1Session(base_url="https://project.supabase.co/rest/v1")
    client.send(httpx.Request("GET", "https://project.supabase.co/rest/v1/ai_tasks"))

    assert len(sent) == 1
    assert restriction.is_restricted() is False
    assert restriction.seconds_remaining() == 0.0


# ── fallback, recovery and cache correctness ──────────────────────────────


@pytest.mark.asyncio
async def test_the_in_memory_fallback_still_serves_tasks_during_a_restriction():
    client = _CountingClient(error=quota_error())
    repo = _repo(client)

    created = await repo.create_task(OWNER, event_task_data())
    assert created is not None
    assert repo.fallback_active is True

    tasks = await repo.list_event_tasks(OWNER, 20)
    assert [task.id for task in tasks] == [created.id]
    assert client.requests == 1, "the degraded read is memory-only"


@pytest.mark.asyncio
async def test_a_successful_probe_restores_visibility_and_the_negative_cache(clock):
    client = _CountingClient(error=quota_error())
    repo = _repo(client)

    assert await repo.list_event_tasks(OWNER, 20) == []
    assert client.requests == 1

    clock[0] += restriction.BASE_COOLDOWN_SECONDS + 1
    client.error = None
    client.rows = [event_row()]

    assert [task.id for task in await repo.list_event_tasks(OWNER, 20)] == [7]
    assert restriction.is_restricted() is False
    assert repo.fallback_active is False
    assert repo.fallback_reason == ""
    assert repo._event_empty_until == {}, "a non-empty answer is never cached"
    assert client.requests == 2

    # The same call after recovery is a fresh durable read, not a memory answer.
    assert [task.id for task in await repo.list_event_tasks(OWNER, 20)] == [7]
    assert client.requests == 3


@pytest.mark.asyncio
async def test_an_empty_durable_read_after_recovery_backs_the_negative_cache(clock):
    client = _CountingClient(error=quota_error())
    repo = _repo(client)

    assert await repo.list_event_tasks(OWNER, 20) == []
    clock[0] += restriction.BASE_COOLDOWN_SECONDS + 1
    client.error = None
    client.rows = []

    assert await repo.list_event_tasks(OWNER, 20) == []
    assert repo._event_empty_until.get(OWNER) is not None
    assert repo.fallback_active is False

    assert await repo.list_event_tasks(OWNER, 20) == []
    assert client.requests == 2, "the healthy empty answer is cached again"


def test_the_degraded_note_names_the_restriction_not_an_outage():
    from backend.ai.task_management_interface import (
        FALLBACK_NOTE,
        FALLBACK_RESOURCE_NOTE,
        FALLBACK_RESTRICTED_NOTE,
        fallback_note,
    )

    assert fallback_note(FALLBACK_REASON_RESTRICTED) == FALLBACK_RESTRICTED_NOTE
    assert "egress quota" in FALLBACK_RESTRICTED_NOTE
    assert "Supabase unavailable" not in FALLBACK_RESTRICTED_NOTE
    assert fallback_note(FALLBACK_REASON_UNAVAILABLE) == FALLBACK_NOTE
    assert fallback_note(FALLBACK_REASON_LOCAL_RESOURCE) == FALLBACK_RESOURCE_NOTE
    assert fallback_note("") == FALLBACK_NOTE


@pytest.mark.asyncio
async def test_an_ordinary_failure_keeps_the_existing_semantics():
    client = _CountingClient(error=httpx.ConnectError("connection refused"))
    repo = _repo(client)

    assert await repo.list_event_tasks(OWNER, 20) == []
    assert await repo.list_event_tasks(OWNER, 20) == []

    assert client.requests == 2, "transient failures keep being attempted"
    assert repo.fallback_reason == FALLBACK_REASON_UNAVAILABLE
    assert restriction.is_restricted() is False


# ── cooldown and probe semantics ──────────────────────────────────────────


def test_the_window_fails_fast_and_admits_exactly_one_probe(clock):
    restriction.note_restriction()
    assert restriction.seconds_remaining() == pytest.approx(
        restriction.BASE_COOLDOWN_SECONDS
    )
    with pytest.raises(SupabaseRestricted):
        restriction.raise_if_restricted()

    clock[0] += restriction.BASE_COOLDOWN_SECONDS + 1
    with restriction.request_scope() as probe:
        assert probe is True
        with pytest.raises(SupabaseRestricted):
            with restriction.request_scope():
                pass


def test_a_refused_probe_escalates_but_stays_bounded(clock):
    restriction.note_restriction()

    clock[0] += restriction.BASE_COOLDOWN_SECONDS + 1
    restriction.note_restriction()  # the probe was refused again
    assert restriction.seconds_remaining() == pytest.approx(120.0)

    for _ in range(20):
        clock[0] += restriction.MAX_COOLDOWN_SECONDS + 1
        restriction.note_restriction()
    assert restriction.seconds_remaining() == pytest.approx(
        restriction.MAX_COOLDOWN_SECONDS
    )


def test_a_probe_failure_without_a_restriction_rearms_the_same_window(clock):
    restriction.note_restriction()
    clock[0] += restriction.BASE_COOLDOWN_SECONDS + 1

    with pytest.raises(httpx.ConnectError):
        with restriction.request_scope() as probe:
            assert probe is True
            raise httpx.ConnectError("transport blip")

    assert restriction.is_restricted() is True
    assert restriction.seconds_remaining() == pytest.approx(
        restriction.BASE_COOLDOWN_SECONDS
    )
    assert restriction.snapshot()["cooldown_seconds"] == pytest.approx(
        restriction.BASE_COOLDOWN_SECONDS
    )


def test_a_straggler_success_never_clears_an_open_window(clock):
    restriction.note_restriction()
    clock[0] += 5.0

    restriction.note_success()

    assert restriction.is_restricted() is True


def test_the_probe_slot_is_released_after_a_successful_probe(clock):
    transport = pytest.importorskip("backend.db.transport")
    assert transport is not None
    restriction.note_restriction()
    clock[0] += restriction.BASE_COOLDOWN_SECONDS + 1

    with restriction.request_scope() as probe:
        assert probe is True
    restriction.note_success()

    assert restriction.is_restricted() is False
    with restriction.request_scope() as probe:
        assert probe is False, "a healthy project needs no probe"
