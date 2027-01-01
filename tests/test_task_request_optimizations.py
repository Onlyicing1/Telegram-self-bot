"""Focused tests for the R1/R2/R3 database-request optimizations.

R1 — ``TaskAnswerResolver`` must not query waiting-answer occurrences for an
     owner message that has no reply target which could ever correlate.
R2 — ``TaskOutcomeNotifier`` must prove opt-out from the row its caller
     already holds instead of paying two reads first.
R3 — ``SupabaseTaskRepository.advance_next_run`` must write the boundary with
     ONE CAS PATCH, keeping the version bump and the todo invariant, without
     the pre-read ``update_task`` needs for merged-row validation.

Every test asserts the preserved behavior alongside the saved request, so a
future change that drops a correctness check fails here rather than silently
losing an answer, a notification or a concurrency guard.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.ai.database.task_repository import (
    InMemoryTaskRepository,
    SupabaseTaskRepository,
)
from backend.ai.task_answers import TaskAnswerResolver
from backend.ai.task_contract import (
    ACTION_RUNS_KEY,
    PENDING_QUESTION_KEY,
    build_pending_question,
)
from backend.ai.task_event_dispatcher import TaskEventDispatcher
from backend.ai.task_notifications import TaskOutcomeNotifier
from backend.ai.task_scheduler import TaskScheduler

pytestmark = pytest.mark.asyncio

OWNER = 10
CHAT = 100
QUESTION_ID = 500
BOUNDARY = datetime(2026, 11, 29, 10, 4, tzinfo=timezone.utc)


async def test_the_event_task_query_carries_its_call_site_label(monkeypatch):
    """The per-message query is attributable without trusting payload bytes."""
    import backend.db.client as db_client

    labels: list[str] = []

    async def _fake_run_sync(fn, *args, timeout=None, egress_label="", **kwargs):
        labels.append(egress_label)
        return fn()

    monkeypatch.setattr(db_client, "run_sync_db", _fake_run_sync)
    client = _Client(rows=[])
    repo = SupabaseTaskRepository(client)

    assert await repo.list_event_tasks(OWNER, 20) == []
    assert labels == ["task_event_query"]


# ── R1: TaskAnswerResolver ─────────────────────────────────────────────────


class _AnswerRepo:
    """Counts exactly which repository operations the resolver performs."""

    def __init__(self, parked=None, resumed=True):
        self.parked = list(parked or [])
        self.resumed = resumed
        self.calls: list[str] = []

    async def list_waiting_answer_occurrences(self, owner_id, limit=20):
        self.calls.append("list_waiting_answer_occurrences")
        return list(self.parked)

    async def resume_waiting_for_answer(
        self, owner_id, task_id, occurrence_key, *, answer, answer_metadata
    ):
        self.calls.append("resume_waiting_for_answer")
        if not self.resumed:
            return None
        return SimpleNamespace(status="retry_pending")


def _parked(*, chat_id=CHAT, message_id=QUESTION_ID):
    record = build_pending_question(
        action=1,
        chat_id=chat_id,
        message_id=message_id,
        question_text="Which one?",
        asked_at="2026-11-29T10:00:00+00:00",
    )
    return SimpleNamespace(
        id=1,
        task_id=5,
        owner_id=OWNER,
        occurrence_key="5:2026-11-29T10:00:00+00:00",
        version=3,
        status="waiting_answer",
        result_metadata={PENDING_QUESTION_KEY: record, ACTION_RUNS_KEY: []},
        error_metadata={},
    )


def _event(**overrides):
    event = {
        "chat_id": CHAT,
        "sender_id": OWNER,
        "message_id": 900,
        "reply_to_message_id": QUESTION_ID,
        "text": "the second one",
    }
    event.update(overrides)
    return event


async def test_non_reply_owner_message_skips_the_waiting_answer_query():
    repo = _AnswerRepo(parked=[_parked()])
    resolver = TaskAnswerResolver(repo, OWNER)

    assert await resolver.handle_event(_event(reply_to_message_id=None, text="just chatting")) is False
    assert repo.calls == []


@pytest.mark.parametrize("target", [None, 0, -1, True, False, "500", 500.0])
async def test_a_reply_target_that_cannot_correlate_skips_the_query(target):
    repo = _AnswerRepo(parked=[_parked()])
    resolver = TaskAnswerResolver(repo, OWNER)

    assert await resolver.handle_event(_event(reply_to_message_id=target)) is False
    assert repo.calls == []


async def test_a_valid_reply_still_queries_and_consumes():
    repo = _AnswerRepo(parked=[_parked()])
    resolver = TaskAnswerResolver(repo, OWNER)

    assert await resolver.handle_event(_event()) is True
    assert repo.calls == [
        "list_waiting_answer_occurrences",
        "resume_waiting_for_answer",
    ]


async def test_a_reply_to_a_different_message_still_queries_but_consumes_nothing():
    repo = _AnswerRepo(parked=[_parked(message_id=QUESTION_ID + 1)])
    resolver = TaskAnswerResolver(repo, OWNER)

    assert await resolver.handle_event(_event()) is False
    assert repo.calls == ["list_waiting_answer_occurrences"]


async def test_a_losing_resume_cas_is_reported_as_not_consumed():
    repo = _AnswerRepo(parked=[_parked()], resumed=False)
    resolver = TaskAnswerResolver(repo, OWNER)

    assert await resolver.handle_event(_event()) is False
    assert repo.calls == [
        "list_waiting_answer_occurrences",
        "resume_waiting_for_answer",
    ]


async def test_a_reply_in_another_chat_is_not_consumed():
    repo = _AnswerRepo(parked=[_parked(chat_id=CHAT + 1)])
    resolver = TaskAnswerResolver(repo, OWNER)

    assert await resolver.handle_event(_event()) is False
    assert repo.calls == ["list_waiting_answer_occurrences"]


async def test_owner_chat_and_text_gates_are_unchanged():
    other_owner = _AnswerRepo(parked=[_parked()])
    assert await TaskAnswerResolver(other_owner, OWNER).handle_event(
        _event(sender_id=OWNER + 1)
    ) is False
    assert other_owner.calls == []

    no_chat = _AnswerRepo(parked=[_parked()])
    assert await TaskAnswerResolver(no_chat, OWNER).handle_event(_event(chat_id=None)) is False
    assert no_chat.calls == []

    blank = _AnswerRepo(parked=[_parked()])
    assert await TaskAnswerResolver(blank, OWNER).handle_event(_event(text="   ")) is False
    assert blank.calls == ["list_waiting_answer_occurrences"]


# ── R2: TaskOutcomeNotifier ────────────────────────────────────────────────


class _NotificationRepo:
    def __init__(self, occurrence=None, task=None):
        self.occurrence = occurrence
        self.task = task
        self.calls: list[str] = []

    async def get_occurrence(self, owner_id, task_id, occurrence_key):
        self.calls.append("get_occurrence")
        return self.occurrence

    async def get_task(self, owner_id, task_id):
        self.calls.append("get_task")
        return self.task


class _Service:
    def __init__(self):
        self.sent = []

    async def send(self, notification):
        self.sent.append(notification)
        return True


def _task(**overrides):
    values = {
        "id": 5,
        "owner_id": OWNER,
        "label": "notify",
        "status": "active",
        "notification_destination": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _occurrence(status="succeeded"):
    return SimpleNamespace(
        id=2,
        task_id=5,
        owner_id=OWNER,
        occurrence_key="5:2026-11-29T10:00:00+00:00",
        status=status,
        error_metadata={},
        result_metadata={},
        attempt=1,
    )


async def test_notifier_skips_every_read_when_the_task_has_not_opted_in():
    repo = _NotificationRepo(occurrence=_occurrence())
    service = _Service()
    notifier = TaskOutcomeNotifier(repo, service, OWNER)

    assert await notifier.notify_persisted(5, "k", "succeeded", task=_task()) is False
    assert repo.calls == []
    assert service.sent == []


async def test_notifier_skips_every_read_for_a_deleted_task():
    repo = _NotificationRepo(occurrence=_occurrence())
    notifier = TaskOutcomeNotifier(repo, _Service(), OWNER)

    assert await notifier.notify_persisted(5, "k", "succeeded", task=_task(status="deleted")) is False
    assert repo.calls == []


async def test_an_eligible_task_still_confirms_the_persisted_outcome_and_sends():
    repo = _NotificationRepo(
        occurrence=_occurrence(),
        task=_task(notification_destination={"notify_on_outcome": True}),
    )
    service = _Service()
    notifier = TaskOutcomeNotifier(repo, service, OWNER)

    assert await notifier.notify_persisted(
        5, "k", "succeeded", task=_task(notification_destination={"notify_on_outcome": True})
    ) is True
    # Only the occurrence confirmation is needed; the task row was in hand.
    assert repo.calls == ["get_occurrence"]
    assert len(service.sent) == 1


async def test_an_unconfirmed_outcome_is_still_not_notified():
    repo = _NotificationRepo(
        occurrence=_occurrence(status="running"),
        task=_task(notification_destination={"notify_on_outcome": True}),
    )
    service = _Service()
    notifier = TaskOutcomeNotifier(repo, service, OWNER)

    assert await notifier.notify_persisted(
        5, "k", "succeeded", task=_task(notification_destination={"notify_on_outcome": True})
    ) is False
    assert service.sent == []


async def test_a_caller_without_a_row_proves_opt_out_before_reading_the_occurrence():
    repo = _NotificationRepo(occurrence=_occurrence(), task=_task())
    notifier = TaskOutcomeNotifier(repo, _Service(), OWNER)

    assert await notifier.notify_persisted(5, "k", "succeeded") is False
    assert repo.calls == ["get_task"], "opt-out needs the task read only, never the occurrence read"


async def test_a_foreign_row_is_never_trusted():
    repo = _NotificationRepo(
        occurrence=_occurrence(),
        task=_task(notification_destination={"notify_on_outcome": True}),
    )
    service = _Service()
    notifier = TaskOutcomeNotifier(repo, service, OWNER)
    foreign = _task(owner_id=OWNER + 1)

    assert await notifier.notify_persisted(5, "k", "succeeded", task=foreign) is True
    # The foreign row proved nothing, so the task opt-in and occurrence
    # confirmation reads both still happened.
    assert repo.calls == ["get_task", "get_occurrence"]
    assert len(service.sent) == 1


class _RecordingNotifier:
    def __init__(self):
        self.calls = []

    async def notify_persisted(self, task_id, occurrence_key, status, *, task=None):
        self.calls.append(
            {"task_id": task_id, "key": occurrence_key, "status": status, "task": task}
        )
        return True


class _ClaimRepo:
    def __init__(self):
        self.claimed = []

    async def claim_occurrence(self, owner_id, task_id, occurrence_key, *, occurrence=None):
        self.claimed.append((owner_id, task_id, occurrence_key))
        return SimpleNamespace(
            status="running", task_id=task_id, occurrence_key=occurrence_key,
            version=1, attempt=1,
        )


class _Coordinator:
    async def execute(self, occurrence, now=None):
        return SimpleNamespace(status="succeeded", success=True)


async def test_scheduler_passes_the_due_row_to_the_notifier():
    notifier = _RecordingNotifier()
    scheduler = TaskScheduler(_ClaimRepo(), OWNER, _Coordinator(), notifier)
    task = _task()
    occurrence = SimpleNamespace(
        task_id=5, occurrence_key="k", version=1, status="claimed", attempt=1
    )

    assert await scheduler._execute_claimed(
        occurrence, datetime.now(timezone.utc), task
    ) is True
    assert notifier.calls[0]["task"] is task
    assert notifier.calls[0]["status"] == "succeeded"


async def test_dispatcher_passes_the_matched_row_to_the_notifier():
    notifier = _RecordingNotifier()
    dispatcher = TaskEventDispatcher(_ClaimRepo(), OWNER, _Coordinator(), notifier)
    task = _task()
    occurrence = SimpleNamespace(
        task_id=5, occurrence_key="k", version=1, status="claimed", attempt=1
    )

    await dispatcher._execute_one(task, occurrence)
    assert notifier.calls and notifier.calls[0]["task"] is task


# ── R3: advance_next_run ───────────────────────────────────────────────────


def _row_task(**overrides):
    row = {
        "id": 7,
        "owner_id": OWNER,
        "label": "advance",
        "status": "active",
        "version": 4,
        "schedule_type": "interval",
        "schedule": {"seconds": 240},
        "timezone": "Asia/Tehran",
        "next_run_at": "2026-11-29T10:04:00+00:00",
        "actions": [{"name": "send_message", "arguments": {"text": "hello"}}],
        "notification_destination": {},
        "created_at": "2026-11-29T10:00:00+00:00",
        "updated_at": "2026-11-29T10:00:00+00:00",
        "terminal_at": None,
    }
    row.update(overrides)
    return row


class _Query:
    def __init__(self, sink):
        self.sink = sink
        self.payload = None
        self.filters = []

    def update(self, payload):
        self.sink["updates"] += 1
        self.payload = payload
        return self

    def select(self, *_args, **_kwargs):
        self.sink["selects"] += 1
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def neq(self, key, value):
        self.filters.append((key, value))
        return self

    def execute(self):
        self.sink["queries"].append(
            {"payload": self.payload, "filters": list(self.filters)}
        )
        if self.sink["error"] is not None:
            raise self.sink["error"]
        return SimpleNamespace(data=self.sink["rows"])


class _Client:
    def __init__(self, rows=None, error=None):
        self.sink = {
            "updates": 0,
            "selects": 0,
            "queries": [],
            "rows": list(rows or []),
            "error": error,
            "tables": [],
        }

    def table(self, name):
        self.sink["tables"].append(name)
        return _Query(self.sink)


def _payload(**overrides):
    payload = {
        "label": "interval",
        "status": "active",
        "schedule_type": "interval",
        "schedule": {"seconds": 240},
        "timezone": "Asia/Tehran",
        "next_run_at": BOUNDARY,
        "actions": [{"name": "send_message", "arguments": {"text": "hello"}}],
        "notification_destination": {},
    }
    payload.update(overrides)
    return payload


async def test_advance_next_run_is_one_cas_write_and_no_read():
    client = _Client(rows=[_row_task()])
    repo = SupabaseTaskRepository(client)

    updated = await repo.advance_next_run(OWNER, 7, 3, BOUNDARY)

    assert client.sink["updates"] == 1
    assert client.sink["selects"] == 0
    assert client.sink["tables"] == ["ai_tasks"]
    query = client.sink["queries"][0]
    assert ("id", 7) in query["filters"]
    assert ("owner_id", OWNER) in query["filters"]
    assert ("version", 3) in query["filters"]
    # The merged-row rule "a todo has no next run" is now a write predicate.
    assert ("schedule_type", "todo") in query["filters"]
    assert query["payload"]["version"] == 4
    assert str(query["payload"]["next_run_at"]).startswith("2026-11-29T10:04:00")
    assert updated.version == 4
    assert updated.next_run_at == BOUNDARY


async def test_advance_next_run_keeps_the_user_interval_definition():
    client = _Client(rows=[_row_task()])
    repo = SupabaseTaskRepository(client)

    updated = await repo.advance_next_run(OWNER, 7, 3, BOUNDARY)

    assert updated.schedule == {"seconds": 240}
    assert updated.schedule_type == "interval"


async def test_a_stale_version_returns_none_without_raising():
    client = _Client(rows=[])
    repo = SupabaseTaskRepository(client)

    assert await repo.advance_next_run(OWNER, 7, 2, BOUNDARY) is None


async def test_advance_next_run_degrades_to_the_fallback_on_failure():
    fallback = InMemoryTaskRepository()
    seeded = await fallback.create_task(OWNER, _payload())
    repo = SupabaseTaskRepository(_Client(error=RuntimeError("boom")), fallback=fallback)
    boundary = BOUNDARY + timedelta(seconds=240)

    updated = await repo.advance_next_run(OWNER, seeded.id, seeded.version, boundary)

    assert updated is not None
    assert updated.next_run_at == boundary
    assert updated.version == seeded.version + 1
    assert updated.fallback_backend == "InMemoryTaskRepository"
    assert repo.fallback_active is True


async def test_advance_next_run_rejects_a_non_datetime_boundary():
    client = _Client(rows=[_row_task()])
    repo = SupabaseTaskRepository(client)

    with pytest.raises(ValueError):
        await repo.advance_next_run(OWNER, 7, 3, "2026-11-29T10:04:00+00:00")
    assert client.sink["updates"] == 0


async def test_in_memory_advance_preserves_the_interval_and_bumps_the_version():
    repo = InMemoryTaskRepository()
    created = await repo.create_task(OWNER, _payload())
    boundary = created.next_run_at + timedelta(seconds=240)

    updated = await repo.advance_next_run(OWNER, created.id, created.version, boundary)

    assert updated.schedule == {"seconds": 240}
    assert updated.next_run_at == boundary
    assert updated.version == created.version + 1


async def test_scheduler_advance_keeps_the_user_interval_unchanged():
    repo = InMemoryTaskRepository()
    created = await repo.create_task(OWNER, _payload())
    scheduler = TaskScheduler(repo, OWNER)

    reference = created.next_run_at + timedelta(seconds=1)
    assert await scheduler.run_once(reference) == 1

    refreshed = await repo.get_task(OWNER, created.id)
    assert refreshed.schedule == {"seconds": 240}
    assert refreshed.next_run_at == created.next_run_at + timedelta(seconds=240)
    assert refreshed.version == created.version + 1
