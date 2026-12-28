"""Regression tests for proven Supabase request/body hotspots.

These tests drive the real persistence/service paths against transport doubles,
so their payload sizes and call counts come from the application code rather
than a hand-written expectation. No live Supabase, Render or Telegram request
is made.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from backend.ai import chat_interaction, chat_modes, content_language, credential_source
from backend.ai.database.task_repository import (
    InMemoryTaskRepository,
    SupabaseTaskRepository,
)
from backend.ai.task_scheduler import TaskScheduler
from backend.db import client as db_client
from backend.helper import inline_engine

OWNER = 777
CHAT = -1001234567890
MSG = 42
NOW_TEXT = "2026-12-28T12:00:00+00:00"


# ── bot_settings write path ─────────────────────────────────────────────────


class _Query:
    def __init__(self, client: "_BotSettingsDB", table: str) -> None:
        self.client = client
        self.table = table
        self.op = ""
        self.payload: Any = None
        self.on_conflict = ""
        self.filters: list[tuple[str, Any]] = []
        self.limit_value: int | None = None

    def select(self, *args, **kwargs):
        self.op = "select"
        return self

    def insert(self, payload):
        self.op = "insert"
        self.payload = payload
        return self

    def update(self, payload):
        self.op = "update"
        self.payload = payload
        return self

    def upsert(self, payload, on_conflict=None):
        self.op = "upsert"
        self.payload = payload
        self.on_conflict = on_conflict or ""
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def maybe_single(self):
        return self

    def execute(self):
        self.client.calls.append({
            "table": self.table,
            "op": self.op,
            "payload": self.payload,
            "on_conflict": self.on_conflict,
            "filters": list(self.filters),
        })
        if self.client.error is not None:
            raise self.client.error
        if self.table != "bot_settings":
            return SimpleNamespace(data=[])
        if self.op in ("insert", "upsert"):
            payloads = self.payload if isinstance(self.payload, list) else [self.payload]
            for payload in payloads:
                self.client.rows[payload["key"]] = dict(payload)
            return SimpleNamespace(data=payloads)
        if self.op == "update":
            key = dict(self.filters).get("key")
            if key in self.client.rows:
                self.client.rows[key].update(self.payload)
            return SimpleNamespace(data=[])
        return SimpleNamespace(data=list(self.client.rows.values()))


class _NoUpsertQuery(_Query):
    upsert = None


class _BotSettingsDB:
    def __init__(self, *, with_upsert: bool = True, error: Exception | None = None) -> None:
        self.with_upsert = with_upsert
        self.error = error
        self.rows: dict[str, dict[str, Any]] = {}
        self.calls: list[dict[str, Any]] = []

    def table(self, name: str):
        query_cls = _Query if self.with_upsert else _NoUpsertQuery
        return query_cls(self, name)


@pytest.mark.asyncio
async def test_bot_settings_write_uses_one_upsert_and_no_prewrite_select(monkeypatch):
    fake = _BotSettingsDB(with_upsert=True)
    monkeypatch.setattr(db_client, "get_db", lambda: fake)

    assert await db_client.settings_document_write("doc-key", "first") is True
    assert await db_client.settings_document_write("doc-key", "second") is True

    assert [call["op"] for call in fake.calls] == ["upsert", "upsert"]
    assert all(call["on_conflict"] == "key" for call in fake.calls)
    assert [call["payload"] for call in fake.calls] == [
        {"key": "doc-key", "value": "first", "value_type": "str"},
        {"key": "doc-key", "value": "second", "value_type": "str"},
    ]
    assert fake.rows["doc-key"]["value"] == "second"


@pytest.mark.asyncio
async def test_bot_settings_write_keeps_fallback_without_upsert(monkeypatch):
    fake = _BotSettingsDB(with_upsert=False)
    monkeypatch.setattr(db_client, "get_db", lambda: fake)

    assert await db_client.settings_document_write("doc-key", "first") is True
    assert await db_client.settings_document_write("doc-key", "second") is True

    assert [call["op"] for call in fake.calls] == [
        "select", "insert",       # first write: no row exists
        "select", "update",       # second write: row exists
    ]
    assert fake.rows["doc-key"]["value"] == "second"


@pytest.mark.asyncio
async def test_bot_settings_upsert_failure_is_reported_once(monkeypatch):
    fake = _BotSettingsDB(with_upsert=True, error=RuntimeError("write refused"))
    monkeypatch.setattr(db_client, "get_db", lambda: fake)

    assert await db_client.settings_document_write("doc-key", "value") is False
    assert [call["op"] for call in fake.calls] == ["upsert"]


# ── AI interaction document size and write count ────────────────────────────


class _Store:
    def __init__(self) -> None:
        self.docs: dict[str, str] = {}
        self.writes: list[tuple[str, str]] = []
        self.gate: asyncio.Event | None = None
        self.write_ok = True
        self.events: list[str] = []

    async def read(self, key: str):
        return self.docs.get(key), True

    async def write(self, key: str, value: str) -> bool:
        self.events.append(f"write:{key}")
        if not self.write_ok:
            return False
        self.docs[key] = value
        self.writes.append((key, value))
        return True


def _body_size(document: str) -> int:
    return len(json.dumps({"value": document}, separators=(",", ":")).encode("utf-8"))


def _legacy_document(record: dict[str, Any], request_id: str) -> str:
    # The pre-fix serialization dumped the full parsed record with every
    # duplicate field present.
    return json.dumps(
        {
            "schema_version": 1,
            "requests": {request_id: record},
            "updated_at": NOW_TEXT,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


@pytest.fixture
def interaction_store(monkeypatch):
    store = _Store()
    monkeypatch.setattr(db_client, "settings_document_state", store.read)
    monkeypatch.setattr(db_client, "settings_document_write", store.write)
    old_owner = inline_engine.get_owner_id()
    inline_engine.set_owner_id(OWNER)
    chat_modes.reset_for_tests()
    chat_interaction.reset_for_tests()
    content_language.reset_for_tests()
    yield store
    inline_engine.set_owner_id(old_owner)
    chat_modes.reset_for_tests()
    chat_interaction.reset_for_tests()
    content_language.reset_for_tests()


def _capabilities() -> dict[str, bool]:
    return {key: True for key in chat_interaction.CAPABILITY_KEYS}


@pytest.mark.asyncio
async def test_large_replace_answer_is_stored_without_duplicate_fields(interaction_store):
    store = interaction_store
    prompt = "Q" * chat_interaction.PROMPT_LIMIT
    answer = "A" * 20000
    record, error = await chat_interaction.register_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG, mode="replace",
        prompt=prompt, display_prompt=prompt, show_question=False,
        capabilities=_capabilities(),
    )
    assert error == "" and record is not None
    rid = record["id"]
    assert await chat_interaction.update_request(
        rid, status="completed", rendered_chunks=[answer], response_text=answer,
        sources=[], capabilities=_capabilities(),
    ) is True

    stored = store.docs[chat_interaction.DOCUMENT_KEY]
    stored_record = json.loads(stored)["requests"][rid]
    assert "display_prompt" not in stored_record, "identical prompt alias must not be stored twice"
    assert "response_text" not in stored_record, "identical answer alias must not be stored twice"
    restored = await chat_interaction.get_request(rid)
    assert restored is not None
    assert restored["display_prompt"] == prompt
    assert restored["response_text"] == answer
    assert restored["rendered_chunks"] == [answer]

    legacy_size = _body_size(_legacy_document(restored, rid))
    new_size = _body_size(stored)
    assert new_size < legacy_size * 0.65, (new_size, legacy_size)

    # A later small lifecycle update still uses the compact document.
    assert await chat_interaction.update_request(rid, status="closed") is True
    closed_size = _body_size(store.docs[chat_interaction.DOCUMENT_KEY])
    assert closed_size < legacy_size * 0.65, (closed_size, legacy_size)


@pytest.mark.asyncio
async def test_edit_companion_duplicate_is_not_stored_twice(interaction_store):
    store = interaction_store
    answer = "B" * 12000
    body = "**AI · Response**\n\nAnswer delivered above."
    record, error = await chat_interaction.register_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG, mode="edit",
        prompt="the question", display_prompt="the question",
        show_question=False, capabilities=_capabilities(),
    )
    assert error == "" and record is not None
    rid = record["id"]
    assert await chat_interaction.update_request(
        rid, status="completed", companion_text=body, rendered_chunks=[body],
        response_text=answer, sources=[], capabilities=_capabilities(),
    ) is True

    raw_record = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])["requests"][rid]
    assert "rendered_chunks" not in raw_record
    assert raw_record["companion_text"] == body
    assert raw_record["response_text"] == answer
    restored = await chat_interaction.get_request(rid)
    assert restored is not None
    assert restored["rendered_chunks"] == [body]
    assert restored["response_text"] == answer


@pytest.mark.asyncio
async def test_edit_interaction_attach_writes_once_before_helper_send(interaction_store, monkeypatch):
    store = interaction_store
    events = store.events

    async def fake_send(*args, **kwargs):
        events.append("helper_send")
        return SimpleNamespace(chat_id=CHAT, id=900)

    async def fake_attach(*args, **kwargs):
        return None

    monkeypatch.setattr(chat_interaction, "_helper_client", lambda: object())
    monkeypatch.setattr(chat_interaction, "_send_helper_message", fake_send)
    monkeypatch.setattr(chat_interaction, "_attach_helper_session", fake_attach)

    attached = await chat_interaction.attach_edit_interaction(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt="the question", display_prompt="the question",
        show_question=False, response_text="C" * 8000, answer_message_id=MSG,
    )
    assert attached is not None
    writes = [event for event in events if event.startswith("write:")]
    assert len(writes) == 2, "register+edit_ready must be one write, then one completion write"
    write_positions = [i for i, event in enumerate(events) if event.startswith("write:")]
    send_position = events.index("helper_send")
    assert write_positions[0] < send_position < write_positions[1]
    raw = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])["requests"][attached["request_id"]]
    assert raw["status"] == "completed"
    assert raw["helper_message_ids"] == [900]


@pytest.mark.asyncio
async def test_noop_interaction_update_does_not_write(interaction_store):
    store = interaction_store
    record, _error = await chat_interaction.register_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG, mode="edit",
        prompt="q", display_prompt="q", show_question=False,
        capabilities=_capabilities(),
    )
    assert record is not None
    rid = record["id"]
    writes_before = len(store.writes)
    assert await chat_interaction.update_request(rid, status="registered") is True
    assert len(store.writes) == writes_before
    assert await chat_interaction.update_request(rid, status="edit_ready") is True
    assert len(store.writes) == writes_before + 1


@pytest.mark.asyncio
async def test_concurrent_interaction_updates_do_not_lose_other_records(interaction_store):
    store = interaction_store
    first, _ = await chat_interaction.register_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG, mode="edit",
        prompt="one", display_prompt="one", show_question=False,
        capabilities=_capabilities(),
    )
    second, _ = await chat_interaction.register_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG + 1, mode="edit",
        prompt="two", display_prompt="two", show_question=False,
        capabilities=_capabilities(),
    )
    assert first is not None and second is not None
    results = await asyncio.gather(
        chat_interaction.update_request(first["id"], status="completed"),
        chat_interaction.update_request(second["id"], status="failed"),
    )
    assert results == [True, True]
    stored_first = await chat_interaction.get_request(first["id"])
    stored_second = await chat_interaction.get_request(second["id"])
    assert stored_first is not None and stored_first["status"] == "completed"
    assert stored_second is not None and stored_second["status"] == "failed"


@pytest.mark.asyncio
async def test_failed_interaction_write_leaves_cache_unchanged_and_retry_succeeds(interaction_store):
    store = interaction_store
    record, _ = await chat_interaction.register_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG, mode="edit",
        prompt="q", display_prompt="q", show_question=False,
        capabilities=_capabilities(),
    )
    assert record is not None
    rid = record["id"]
    store.write_ok = False
    assert await chat_interaction.update_request(rid, status="edit_ready") is False
    cached = await chat_interaction.get_request(rid)
    assert cached is not None and cached["status"] == "registered"

    store.write_ok = True
    assert await chat_interaction.update_request(rid, status="edit_ready") is True
    persisted = await chat_interaction.get_request(rid)
    assert persisted is not None and persisted["status"] == "edit_ready"
    assert len(store.writes) == 2  # register + one successful retry, never a duplicate failed write


@pytest.mark.asyncio
async def test_reopening_callback_view_does_not_write(interaction_store, monkeypatch):
    store = interaction_store
    record, _ = await chat_interaction.register_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG, mode="edit",
        prompt="q", display_prompt="q", show_question=False,
        capabilities=_capabilities(),
    )
    assert record is not None
    rid = record["id"]
    assert await chat_interaction.update_request(
        rid, status="completed", final_message_id=900, helper_message_ids=[900]
    ) is True

    async def fake_edit(*args, **kwargs):
        return True

    monkeypatch.setattr(chat_interaction, "_edit_reply_message", fake_edit)
    writes_before = len(store.writes)
    assert await chat_interaction.edit_reply_view(rid, CHAT, 900, "answer") is True
    assert len(store.writes) == writes_before


@pytest.mark.asyncio
async def test_small_setting_write_is_isolated_from_large_interaction_document(interaction_store):
    store = interaction_store
    prompt = "Q" * chat_interaction.PROMPT_LIMIT
    answer = "A" * 20000
    record, _ = await chat_interaction.register_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG, mode="replace",
        prompt=prompt, display_prompt=prompt, show_question=False,
        capabilities=_capabilities(),
    )
    assert record is not None
    assert await chat_interaction.update_request(
        record["id"], status="completed", rendered_chunks=[answer], response_text=answer,
    ) is True
    large_document = store.docs[chat_interaction.DOCUMENT_KEY]
    writes_before = len(store.writes)

    saved, _detail = await content_language.set_language("fa")
    assert saved is True
    new_writes = store.writes[writes_before:]
    assert [key for key, _value in new_writes] == [content_language.DOCUMENT_KEY]
    assert len(new_writes[0][1].encode("utf-8")) < 1024
    assert store.docs[chat_interaction.DOCUMENT_KEY] == large_document


# ── scheduler hint reliability ──────────────────────────────────────────────


class _TaskQuery:
    def __init__(self, client: "_TaskClient", table: str) -> None:
        self.client = client
        self.table = table
        self.op = "select"
        self.filters: list[tuple[str, Any]] = []
        self.limit_value = None

    def select(self, *args, **kwargs): return self
    def update(self, payload): self.op = "update"; return self
    def eq(self, key, value): self.filters.append((key, value)); return self
    def order(self, *args, **kwargs): return self
    def limit(self, value): self.limit_value = value; return self
    def maybe_single(self): return self

    def execute(self):
        self.client.calls.append((self.op, self.table, list(self.filters), self.limit_value))
        if self.client.error is not None:
            raise self.client.error
        return SimpleNamespace(data=list(self.client.rows))


class _TaskClient:
    def __init__(self, rows=None, error=None) -> None:
        self.rows = list(rows or [])
        self.error = error
        self.calls = []

    def table(self, name):
        return _TaskQuery(self, name)


@pytest.mark.asyncio
async def test_hint_state_distinguishes_empty_from_failed_read():
    empty = SupabaseTaskRepository(_TaskClient(rows=[], error=None), InMemoryTaskRepository())
    assert await empty.next_run_hint_state(OWNER) == (None, True)
    assert await empty.next_run_hint(OWNER) is None

    failed_client = _TaskClient(rows=[], error=RuntimeError("connection refused"))
    failed = SupabaseTaskRepository(failed_client, InMemoryTaskRepository())
    assert await failed.next_run_hint_state(OWNER) == (None, False)
    assert await failed.next_run_hint(OWNER) is None
    assert failed.fallback_active is False


@pytest.mark.asyncio
async def test_scheduler_queries_due_tasks_when_hint_read_is_unknown():
    class _UnknownHintRepo(InMemoryTaskRepository):
        def __init__(self):
            super().__init__()
            self.due_queries = 0

        async def next_run_hint_state(self, owner_id):
            return None, False

        async def list_due_tasks(self, owner_id, now, limit=10):
            self.due_queries += 1
            return await super().list_due_tasks(owner_id, now, limit)

    repo = _UnknownHintRepo()
    scheduler = TaskScheduler(repo, OWNER)
    await scheduler.run_once()
    assert repo.due_queries == 1


# ── credential source fallback ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_credential_lookup_falls_back_to_env_when_vault_rpc_fails(monkeypatch):
    credential_source.reset()
    monkeypatch.setenv("TEST_PROVIDER_KEY", "env-secret")
    calls = []

    async def failing_run_sync(fn, *args, **kwargs):
        calls.append(args)
        raise RuntimeError("rpc unavailable")

    monkeypatch.setattr(db_client, "run_sync_db", failing_run_sync)
    records = await credential_source.load("copilot", ("TEST_PROVIDER_KEY",))
    assert [record.secret for record in records] == ["env-secret"]
    assert records[0].source == credential_source.SOURCE_ENV
    assert len(calls) == 1
    credential_source.reset()
