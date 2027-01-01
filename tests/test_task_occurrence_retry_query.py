from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.ai.database.task_repository import InMemoryTaskRepository, SupabaseTaskRepository
from backend.ai.task_scheduler import MAX_RETRIES_PER_WAKE, TaskScheduler

OWNER = 7283627550
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


def _occurrence_row(**overrides):
    row = {
        "id": 1,
        "task_id": 7,
        "owner_id": OWNER,
        "occurrence_key": "due",
        "definition_version": 1,
        "action_snapshot": [{"name": "list_saves", "arguments": {}}],
        "scheduled_for": "2026-12-31T11:00:00+00:00",
        "attempt": 2,
        "status": "retry_pending",
        "claimed_at": None,
        "started_at": None,
        "finished_at": None,
        "retry_at": "2026-12-31T11:50:00+00:00",
        "error_metadata": {},
        "result_metadata": {},
        "preparation_metadata": {},
        "model_routing": {},
        "created_at": "2026-12-31T10:00:00+00:00",
        "updated_at": "2026-12-31T11:00:00+00:00",
    }
    row.update(overrides)
    return row


class _RecordingQuery:
    def __init__(self, client, table_name):
        self.client = client
        self.table_name = table_name
        self.operation = None
        self.selected = None
        self.eq_filters = []
        self.lte_filters = []
        self.orders = []
        self.limit_value = None

    def select(self, columns, **_kwargs):
        self.operation = "select"
        self.selected = columns
        return self

    def eq(self, key, value):
        self.eq_filters.append((key, value))
        return self

    def lte(self, key, value):
        self.lte_filters.append((key, value))
        return self

    def order(self, column, desc=False, **_kwargs):
        self.orders.append((column, desc))
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def execute(self):
        self.client.queries.append(self)
        if self.client.error:
            raise self.client.error
        rows = list(self.client.rows)
        for key, value in self.eq_filters:
            rows = [row for row in rows if row.get(key) == value]
        for key, value in self.lte_filters:
            rows = [row for row in rows if row.get(key) is not None and row[key] <= value]
        for column, desc in reversed(self.orders):
            rows.sort(key=lambda row: row.get(column), reverse=desc)
        if self.limit_value is not None:
            rows = rows[:self.limit_value]
        return SimpleNamespace(data=rows)


class _RecordingClient:
    def __init__(self, rows=None, error=None):
        self.rows = list(rows or [])
        self.error = error
        self.queries = []

    def table(self, name):
        assert name == "ai_task_occurrences"
        return _RecordingQuery(self, name)


def _task_payload(owner_id=OWNER):
    return {
        "label": "Retry task",
        "schedule_type": "interval",
        "schedule": {"seconds": 3600},
        "timezone": "UTC",
        "next_run_at": NOW,
        "actions": [{"name": "list_saves", "arguments": {}}],
        "notification_destination": {"chat_id": 1},
    }


def _occurrence_payload(task_id, key, *, status="retry_pending", retry_at=None, attempt=2):
    return {
        "task_id": task_id,
        "occurrence_key": key,
        "definition_version": 1,
        "action_snapshot": [{"name": "list_saves", "arguments": {}}],
        "scheduled_for": NOW - timedelta(hours=1),
        "attempt": attempt,
        "status": status,
        "retry_at": retry_at,
    }


@pytest.mark.asyncio
async def test_supabase_due_retry_query_shape_excludes_failed_and_scopes_owner():
    client = _RecordingClient(
        [
            _occurrence_row(id=1, occurrence_key="failed-due", status="failed", retry_at="2026-12-31T09:00:00+00:00"),
            _occurrence_row(id=2, occurrence_key="due-later", retry_at="2026-12-31T11:50:00+00:00"),
            _occurrence_row(id=3, occurrence_key="due-earlier", retry_at="2026-12-31T11:40:00+00:00"),
            _occurrence_row(id=4, occurrence_key="due-future", retry_at="2026-12-31T12:01:00+00:00"),
            _occurrence_row(id=5, occurrence_key="due-other-owner", owner_id=OWNER + 1, retry_at="2026-12-31T08:00:00+00:00"),
        ]
    )
    repo = SupabaseTaskRepository(client, InMemoryTaskRepository())

    due = await repo.list_due_retry_occurrences(OWNER, NOW, 10)

    assert [item.occurrence_key for item in due] == ["due-earlier", "due-later"]
    assert len(client.queries) == 1
    query = client.queries[0]
    assert query.operation == "select"
    assert query.selected == "*"
    assert query.eq_filters == [("owner_id", OWNER), ("status", "retry_pending")]
    assert query.lte_filters == [("retry_at", NOW.isoformat())]
    assert query.orders == [("retry_at", False)]
    assert query.limit_value == 10


@pytest.mark.asyncio
async def test_fallback_retry_query_excludes_failed_scopes_owner_sorts_and_bounds():
    fallback = InMemoryTaskRepository()
    task = await fallback.create_task(OWNER, _task_payload())
    other_task = await fallback.create_task(OWNER + 1, _task_payload(OWNER + 1))
    await fallback.create_occurrence(
        OWNER,
        _occurrence_payload(task.id, "failed-due", status="failed", retry_at=NOW - timedelta(minutes=60)),
        task=task,
    )
    await fallback.create_occurrence(
        OWNER + 1,
        _occurrence_payload(other_task.id, "other-owner-due", retry_at=NOW - timedelta(minutes=60)),
        task=other_task,
    )
    await fallback.create_occurrence(
        OWNER,
        _occurrence_payload(task.id, "future", retry_at=NOW + timedelta(minutes=1)),
        task=task,
    )
    for index in reversed(range(12)):
        await fallback.create_occurrence(
            OWNER,
            _occurrence_payload(task.id, f"rp-{index:02d}", retry_at=NOW - timedelta(minutes=12 - index)),
            task=task,
        )

    client = _RecordingClient(error=RuntimeError("database unavailable"))
    repo = SupabaseTaskRepository(client, fallback)
    due = await repo.list_due_retry_occurrences(OWNER, NOW, 10)

    assert [item.occurrence_key for item in due] == [f"rp-{index:02d}" for index in range(10)]
    assert "failed-due" not in {item.occurrence_key for item in due}
    assert repo.fallback_active is True
    assert len(client.queries) == 1
    assert client.queries[0].operation == "select"


@pytest.mark.asyncio
async def test_retry_query_is_read_only_and_claim_cas_preserves_retry_semantics():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload())
    await repo.create_occurrence(
        OWNER,
        _occurrence_payload(task.id, "failed-due", status="failed", retry_at=NOW - timedelta(minutes=10)),
        task=task,
    )
    await repo.create_occurrence(
        OWNER,
        _occurrence_payload(task.id, "retry-due", retry_at=NOW - timedelta(minutes=5)),
        task=task,
    )

    due = await repo.list_due_retry_occurrences(OWNER, NOW, 10)
    assert [item.occurrence_key for item in due] == ["retry-due"]
    stored = await repo.get_occurrence(OWNER, task.id, "retry-due")
    assert stored.status == "retry_pending"

    claimed = await repo.claim_occurrence(OWNER, task.id, "retry-due", occurrence=due[0])
    assert claimed.status == "running"
    assert await repo.claim_occurrence(OWNER, task.id, "retry-due", occurrence=due[0]) is None
    assert await repo.claim_occurrence(OWNER, task.id, "failed-due") is None


@pytest.mark.asyncio
async def test_scheduler_due_retry_call_site_uses_owner_reference_and_limit_ten():
    calls = []

    class _Repo:
        async def list_due_retry_occurrences(self, owner_id, now, limit=10):
            calls.append((owner_id, now, limit))
            return []

    scheduler = TaskScheduler(_Repo(), OWNER)
    assert await scheduler._run_due_retries(NOW) == 0
    assert calls == [(OWNER, NOW, 10)]
    assert MAX_RETRIES_PER_WAKE == 10
