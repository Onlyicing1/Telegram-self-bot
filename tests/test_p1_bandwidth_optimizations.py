"""Focused P1 outbound-bandwidth regressions.

Covers:
- occurrence/task point reads use ``limit(1)`` instead of ``maybe_single()``
  (no PostgREST HTTP 406 on a legitimate missing row);
- scheduler retry discovery skips the occurrence query from a write-through
  invalidated retry hint, while due/unknown/failed hints still query;
- waiting-answer negative cache skips repeated empty owner-reply GETs with
  write-through invalidation and no caching of non-empty/failed reads;
- candidate-pool publication skips an identical fresh document and still
  rewrites before MAX_AGE_S;
- startup STT/TTS apply reuses one ai_config snapshot.

The fakes assert wire shapes (query builders, request counts and serialized
document bytes) and never touch Supabase or Telegram.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.ai import candidate_pool
from backend.ai.database import task_repository
from backend.ai.database.task_repository import InMemoryTaskRepository, SupabaseTaskRepository
from backend.ai.task_scheduler import TaskScheduler

OWNER = 7283627550
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


def _task_row(**overrides):
    row = {
        "id": 7,
        "owner_id": OWNER,
        "label": "P1 task",
        "schedule_type": "interval",
        "schedule": {"seconds": 3600},
        "timezone": "UTC",
        "actions": [{"name": "list_saves", "arguments": {}}],
        "notification_destination": {"chat_id": 1},
        "status": "active",
        "version": 1,
        "next_run_at": NOW.isoformat(),
        "created_at": NOW.isoformat(),
        "updated_at": NOW.isoformat(),
        "terminal_at": None,
    }
    row.update(overrides)
    return row


def _occ_row(**overrides):
    row = {
        "id": 9,
        "task_id": 7,
        "owner_id": OWNER,
        "occurrence_key": "k1",
        "definition_version": 1,
        "action_snapshot": [{"name": "list_saves", "arguments": {}}],
        "scheduled_for": NOW.isoformat(),
        "attempt": 1,
        "status": "claimed",
        "claimed_at": None,
        "started_at": None,
        "finished_at": None,
        "retry_at": None,
        "error_metadata": {},
        "result_metadata": {},
        "preparation_metadata": {},
        "model_routing": {},
        "created_at": NOW.isoformat(),
        "updated_at": NOW.isoformat(),
    }
    row.update(overrides)
    return row


class _P1Query:
    def __init__(self, client, table):
        self.client = client
        self.table = table
        self.op = None
        self.payload = None
        self.filters = []
        self.lte_filters = []
        self.in_filters = []
        self.neq_filters = []
        self.orders = []
        self.limit_value = None
        self.selected = None

    def select(self, columns="*", **_kwargs):
        self.op = "select"
        self.selected = columns
        return self

    def insert(self, payload):
        self.op = "insert"
        self.payload = payload
        return self

    def update(self, payload):
        self.op = "update"
        self.payload = payload
        return self

    def delete(self):
        self.op = "delete"
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def lte(self, key, value):
        self.lte_filters.append((key, value))
        return self

    def in_(self, key, values):
        self.in_filters.append((key, set(values)))
        return self

    def neq(self, key, value):
        self.neq_filters.append((key, value))
        return self

    def order(self, column, desc=False, **_kwargs):
        self.orders.append((column, desc))
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def maybe_single(self):
        self.client.single_calls += 1
        raise RuntimeError("HTTP 406 PGRST116: maybe_single on missing row")

    def _matches(self, row):
        return (
            all(row.get(k) == v for k, v in self.filters)
            and all(
                row.get(k) is not None and row[k] <= v
                for k, v in self.lte_filters
            )
            and all(row.get(k) in v for k, v in self.in_filters)
            and all(row.get(k) != v for k, v in self.neq_filters)
        )

    def execute(self):
        self.client.queries.append({
            "table": self.table,
            "op": self.op,
            "filters": list(self.filters),
            "limit": self.limit_value,
            "selected": self.selected,
            "orders": list(self.orders),
            "payload": copy.deepcopy(self.payload),
        })
        if self.client.error is not None:
            raise self.client.error
        rows = self.client.rows[self.table]
        if self.op == "insert":
            payloads = self.payload if isinstance(self.payload, list) else [self.payload]
            inserted = []
            for payload in payloads:
                row = copy.deepcopy(payload)
                row.setdefault("id", self.client.next_id[self.table])
                self.client.next_id[self.table] += 1
                row.setdefault("created_at", NOW.isoformat())
                row.setdefault("updated_at", NOW.isoformat())
                if self.table == "ai_task_occurrences":
                    row.setdefault("claimed_at", None)
                    row.setdefault("started_at", None)
                    row.setdefault("finished_at", None)
                    row.setdefault("retry_at", None)
                    row.setdefault("attempt", 1)
                    row.setdefault("status", "claimed")
                    row.setdefault("error_metadata", {})
                    row.setdefault("result_metadata", {})
                    row.setdefault("preparation_metadata", {})
                    row.setdefault("model_routing", {})
                rows.append(row)
                inserted.append(copy.deepcopy(row))
            return SimpleNamespace(data=inserted)
        matches = [row for row in rows if self._matches(row)]
        if self.op == "update":
            updated = []
            for row in matches:
                row.update(copy.deepcopy(self.payload))
                if self.table == "ai_task_occurrences" and self.payload.get("status") in {
                    "succeeded", "failed", "cancelled", "expired",
                }:
                    row.setdefault("finished_at", NOW.isoformat())
                updated.append(copy.deepcopy(row))
            return SimpleNamespace(data=updated)
        if self.op == "delete":
            removed = [copy.deepcopy(row) for row in matches]
            for row in matches:
                rows.remove(row)
            return SimpleNamespace(data=removed)
        for column, desc in reversed(self.orders):
            matches.sort(key=lambda row: row.get(column), reverse=desc)
        if self.limit_value is not None:
            matches = matches[: self.limit_value]
        return SimpleNamespace(data=[copy.deepcopy(row) for row in matches])


class _P1Client:
    def __init__(self, *, tasks=None, occurrences=None):
        self.rows = {
            "ai_tasks": [copy.deepcopy(row) for row in (tasks or [])],
            "ai_task_occurrences": [copy.deepcopy(row) for row in (occurrences or [])],
        }
        self.next_id = {"ai_tasks": 100, "ai_task_occurrences": 200}
        self.error = None
        self.queries = []
        self.single_calls = 0

    def table(self, name):
        assert name in self.rows, name
        return _P1Query(self, name)


def _task_payload():
    return {
        "label": "Retry task",
        "schedule_type": "interval",
        "schedule": {"seconds": 3600},
        "timezone": "UTC",
        "next_run_at": NOW,
        "actions": [{"name": "list_saves", "arguments": {}}],
        "notification_destination": {"chat_id": 1},
    }


def _occ_payload(task_id, key, *, status="claimed", retry_at=None, attempt=1, result_metadata=None):
    return {
        "task_id": task_id,
        "occurrence_key": key,
        "definition_version": 1,
        "action_snapshot": [{"name": "list_saves", "arguments": {}}],
        "scheduled_for": NOW,
        "attempt": attempt,
        "status": status,
        "retry_at": retry_at,
        "result_metadata": result_metadata or {},
    }


# ── occurrence/task point reads: no maybe_single()/406 ─────────────────────


@pytest.mark.asyncio
async def test_missing_occurrence_and_task_reads_use_limit_one_not_maybe_single():
    client = _P1Client(tasks=[_task_row()], occurrences=[_occ_row()])
    repo = SupabaseTaskRepository(client, InMemoryTaskRepository())

    found = await repo.get_occurrence(OWNER, 7, "k1")
    missing = await repo.get_occurrence(OWNER, 7, "missing")
    task = await repo.get_task(OWNER, 7)
    missing_task = await repo.get_task(OWNER, 999)

    assert found is not None and found.occurrence_key == "k1"
    assert missing is None
    assert task is not None and task.id == 7
    assert missing_task is None
    assert client.single_calls == 0, "a legitimate missing row must not send maybe_single()"
    assert repo.fallback_active is False
    point_reads = [
        query for query in client.queries
        if query["op"] == "select" and query["table"] in {"ai_tasks", "ai_task_occurrences"}
    ]
    assert point_reads and all(query["limit"] == 1 for query in point_reads)
    assert len(client.queries) == 4


# ── outcome notifier: opt-out task costs one task read, not occurrence+task ─


@pytest.mark.asyncio
async def test_outcome_notifier_opt_out_skips_occurrence_read_for_untrusted_caller():
    from backend.ai.task_notifications import TaskOutcomeNotifier

    calls = []

    class _Repo:
        async def get_task(self, owner_id, task_id):
            calls.append("get_task")
            return SimpleNamespace(
                id=task_id, owner_id=owner_id, status="active",
                notification_destination={},
            )

        async def get_occurrence(self, owner_id, task_id, occurrence_key):
            calls.append("get_occurrence")
            raise AssertionError("an opted-out task must not read the occurrence")

    class _Service:
        async def send(self, notification):
            raise AssertionError("opted-out task must not notify")

    notifier = TaskOutcomeNotifier(_Repo(), _Service(), OWNER)
    assert await notifier.notify_persisted(7, "r1", "retry_pending") is False
    assert calls == ["get_task"]


# ── scheduler retry discovery hint ────────────────────────────────────────


class _RetryHintRepo:
    def __init__(self, hint=None, known=True, *, fail=False):
        self.hint = hint
        self.known = known
        self.fail = fail
        self.retry_queries = 0

    async def retry_hint_state(self, owner_id):
        if self.fail:
            raise RuntimeError("hint failed")
        return self.hint, self.known

    async def list_due_retry_occurrences(self, owner_id, now, limit=10):
        self.retry_queries += 1
        return []

    async def next_run_hint_state(self, owner_id):
        return None, True

    async def list_due_tasks(self, owner_id, now, limit=10):
        return []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hint,known,fail,expected_queries",
    [
        (None, True, False, 0),
        (NOW + timedelta(seconds=30), True, False, 0),
        (NOW, True, False, 1),
        (NOW - timedelta(seconds=1), True, False, 1),
        (None, False, False, 1),
        (None, True, True, 1),
    ],
)
async def test_scheduler_retry_query_is_skipped_only_when_hint_proves_none_due(
    hint, known, fail, expected_queries
):
    repo = _RetryHintRepo(hint, known, fail=fail)
    scheduler = TaskScheduler(repo, OWNER)

    assert await scheduler._run_due_retries(NOW) == 0

    assert repo.retry_queries == expected_queries


@pytest.mark.asyncio
async def test_supabase_retry_hint_caches_empty_reads_and_invalidates_on_occurrence_writes():
    client = _P1Client(tasks=[_task_row()], occurrences=[_occ_row()])
    repo = SupabaseTaskRepository(client, InMemoryTaskRepository())

    assert await repo.retry_hint_state(OWNER) == (None, True)
    assert await repo.retry_hint_state(OWNER) == (None, True)
    hint_queries = [q for q in client.queries if q["table"] == "ai_task_occurrences" and q["selected"] == "retry_at"]
    assert len(hint_queries) == 1
    assert hint_queries[0]["filters"] == [
        ("owner_id", OWNER), ("status", "retry_pending"),
    ]
    assert hint_queries[0]["orders"] == [("retry_at", False)]
    assert hint_queries[0]["limit"] == 1

    fallback = InMemoryTaskRepository()
    task = await fallback.create_task(OWNER, _task_payload())
    future = NOW + timedelta(minutes=5)
    await repo.create_occurrence(
        OWNER, _occ_payload(task.id, "r1", status="retry_pending", retry_at=future, attempt=2),
        task=task,
    )
    assert await repo.retry_hint_state(OWNER) == (future, True)
    assert await repo.retry_hint_state(OWNER) == (future, True)

    due = NOW - timedelta(seconds=5)
    await repo.transition_occurrence(
        OWNER, task.id, "r1", "retry_pending", retry_at=due, attempt=3,
    )
    assert await repo.retry_hint_state(OWNER) == (due, True)

    claimed = await repo.claim_occurrence(OWNER, task.id, "r1")
    assert claimed is not None and claimed.status == "running"
    assert await repo.retry_hint_state(OWNER) == (None, True)


@pytest.mark.asyncio
async def test_supabase_retry_hint_failure_is_unknown_not_cached(monkeypatch):
    client = _P1Client(occurrences=[])
    repo = SupabaseTaskRepository(client, InMemoryTaskRepository())

    client.error = RuntimeError("database unavailable")
    assert await repo.retry_hint_state(OWNER) == (None, False)
    client.error = None
    assert await repo.retry_hint_state(OWNER) == (None, True)
    assert await repo.retry_hint_state(OWNER) == (None, True)

    hint_queries = [q for q in client.queries if q["selected"] == "retry_at"]
    assert len(hint_queries) == 2, "the failed read must not populate the cache; the healthy one must"


@pytest.mark.asyncio
async def test_supabase_retry_hint_expires_and_is_owner_scoped(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(
        task_repository, "time", SimpleNamespace(monotonic=lambda: clock["now"])
    )
    client = _P1Client(
        occurrences=[
            _occ_row(owner_id=OWNER + 1, occurrence_key="other", status="retry_pending",
                     retry_at=NOW.isoformat(), attempt=2),
        ]
    )
    repo = SupabaseTaskRepository(client, InMemoryTaskRepository())

    assert await repo.retry_hint_state(OWNER) == (None, True)
    assert await repo.retry_hint_state(OWNER + 1) == (NOW, True)
    assert len([q for q in client.queries if q["selected"] == "retry_at"]) == 2

    clock["now"] += task_repository._RETRY_HINT_CACHE_TTL_SECONDS + 1
    assert await repo.retry_hint_state(OWNER) == (None, True)
    assert len([q for q in client.queries if q["selected"] == "retry_at"]) == 3


# ── waiting-answer negative cache ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_waiting_answer_empty_read_is_cached_and_invalidated_by_park_and_resume():
    client = _P1Client(tasks=[_task_row()], occurrences=[])
    repo = SupabaseTaskRepository(client, InMemoryTaskRepository())
    fallback = InMemoryTaskRepository()
    task = await fallback.create_task(OWNER, _task_payload())

    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert len(client.queries) == 1

    pending_question = {
        "pending_question": {
            "action": 1,
            "question_chat_id": 1,
            "question_message_id": 2,
            "question_text": "Proceed?",
            "asked_at": NOW.isoformat(),
            "answered": False,
        }
    }
    created = await repo.create_occurrence(
        OWNER,
        _occ_payload(task.id, "ask", status="waiting_answer", result_metadata=pending_question),
        task=task,
    )
    parked = await repo.list_waiting_answer_occurrences(OWNER)
    assert [row.occurrence_key for row in parked] == ["ask"]
    assert created.status == "waiting_answer"

    resumed = await repo.resume_waiting_for_answer(
        OWNER, task.id, "ask", answer="yes",
        answer_metadata={"pending_answer": "yes"},
    )
    assert resumed is not None and resumed.status == "retry_pending"
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    before = len(client.queries)
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert len(client.queries) == before, "the new empty durable read is cached again"


@pytest.mark.asyncio
async def test_waiting_answer_failure_is_not_negatively_cached():
    client = _P1Client(occurrences=[])
    repo = SupabaseTaskRepository(client, InMemoryTaskRepository())

    client.error = RuntimeError("database unavailable")
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert len(client.queries) == 2, "a failed read must never arm the negative cache"


@pytest.mark.asyncio
async def test_waiting_answer_negative_cache_expires(monkeypatch):
    clock = {"now": 2000.0}
    monkeypatch.setattr(
        task_repository, "time", SimpleNamespace(monotonic=lambda: clock["now"])
    )
    client = _P1Client(occurrences=[])
    repo = SupabaseTaskRepository(client, InMemoryTaskRepository())

    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert len(client.queries) == 1

    clock["now"] += task_repository._WAITING_ANSWER_EMPTY_TTL_SECONDS + 1
    assert await repo.list_waiting_answer_occurrences(OWNER) == []
    assert len(client.queries) == 2


# ── candidate pool semantic dedup with freshness ───────────────────────────


@pytest.mark.asyncio
async def test_identical_fresh_candidate_feed_is_not_republished(monkeypatch):
    from backend.db import client as db_client

    clock = {"now": 500.0}
    monkeypatch.setattr(candidate_pool, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    monkeypatch.setattr(candidate_pool, "_last_publish", None)
    calls = []

    async def writer(key, value):
        calls.append((key, value))
        return True

    monkeypatch.setattr(db_client, "settings_document_write", writer)

    feed = {"alpha": ["m1", "m2"], "beta": []}
    assert await candidate_pool.publish(feed) is True
    assert len(calls) == 1
    first_payload = calls[0][1]
    assert calls[0][0] == candidate_pool.POOL_KEY

    assert await candidate_pool.publish(feed) is True
    assert len(calls) == 1, "an identical fresh feed must not resend the document"
    assert len(first_payload.encode("utf-8")) > 0

    assert await candidate_pool.publish({"alpha": ["m1"], "beta": []}) is True
    assert len(calls) == 2

    clock["now"] += candidate_pool._REFRESH_AFTER_S + 1
    assert await candidate_pool.publish({"alpha": ["m1"], "beta": []}) is True
    assert len(calls) == 3, "an identical feed is rewritten before MAX_AGE_S"


@pytest.mark.asyncio
async def test_candidate_feed_tested_available_change_writes(monkeypatch):
    from backend.db import client as db_client

    monkeypatch.setattr(candidate_pool, "time", SimpleNamespace(monotonic=lambda: 10.0))
    monkeypatch.setattr(candidate_pool, "_last_publish", None)
    calls = []

    async def writer(key, value):
        calls.append((key, value))
        return True

    monkeypatch.setattr(db_client, "settings_document_write", writer)

    feed = {"alpha": ["m1"]}
    assert await candidate_pool.publish(feed, tested_available={"alpha": ["m1"]}) is True
    assert await candidate_pool.publish(feed, tested_available={"alpha": ["m1"]}) is True
    assert len(calls) == 1
    assert await candidate_pool.publish(feed, tested_available={"alpha": []}) is True
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_failed_candidate_publish_is_not_remembered(monkeypatch):
    from backend.db import client as db_client

    monkeypatch.setattr(candidate_pool, "time", SimpleNamespace(monotonic=lambda: 20.0))
    monkeypatch.setattr(candidate_pool, "_last_publish", None)
    attempts = []
    ok = {"value": False}

    async def writer(key, value):
        attempts.append((key, value))
        return ok["value"]

    monkeypatch.setattr(db_client, "settings_document_write", writer)

    feed = {"alpha": ["m1"]}
    assert await candidate_pool.publish(feed) is False
    ok["value"] = True
    assert await candidate_pool.publish(feed) is True
    assert len(attempts) == 2, "a failed write must be retried on the next publish"
    assert await candidate_pool.publish(feed) is True
    assert len(attempts) == 2


# ── startup STT/TTS share one ai_config snapshot ───────────────────────────


@pytest.mark.asyncio
async def test_startup_stt_and_tts_apply_share_one_config_read(monkeypatch):
    from backend.runtime.supervisor import RuntimeSupervisor
    from backend.ai import config_store
    from backend.services import gemini_media_engine, stt_engine_factory, tts_service

    reads = []
    snapshot = {
        "provider": "dummy", "model": "m", "stt_model": "", "stt_language": "",
        "stt_passes": 1, "tts_provider": "", "tts_model": "", "tts_voice": "",
    }

    async def get_config(owner_id):
        reads.append(owner_id)
        return dict(snapshot)

    applied = []

    async def apply_stt(config):
        applied.append(("stt", config))
        return {"configured": True, "provider": "gemini"}

    async def apply_tts(config):
        applied.append(("tts", config))
        return {"configured": True, "provider": "openai"}

    monkeypatch.setattr(config_store, "get_config", get_config)
    monkeypatch.setattr(
        gemini_media_engine, "provision_gemini_media_engines",
        lambda: {"configured": True, "model": "gemini-2.5-pro"},
    )
    monkeypatch.setattr(stt_engine_factory, "apply_stt_config_async", apply_stt)
    monkeypatch.setattr(tts_service, "apply_tts_settings_async", apply_tts)

    supervisor = RuntimeSupervisor({
        "API_ID": 1, "API_HASH": "hash", "SESSION_STRING": "session",
        "OWNER_ID": OWNER, "TZ": "UTC",
    })
    await supervisor._provision_media_engines()

    assert reads == [OWNER], "STT and TTS must reuse the one startup snapshot"
    assert [name for name, _ in applied] == ["stt", "tts"]
    assert applied[0][1] == applied[1][1] == snapshot
    assert len(json.dumps(applied[0][1])) > 0
