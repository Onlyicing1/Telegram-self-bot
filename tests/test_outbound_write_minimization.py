"""Focused outbound-write regressions for durable ``bot_settings`` documents.

These tests exercise the real persistence modules against in-memory PostgREST
and document-store stand-ins and measure both write counts and serialized
request-body bytes. They never touch Supabase or Telegram.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.ai import (
    chat_interaction,
    fallback_settings,
    model_maintenance as mm,
    test_snapshot as ts,
)
from backend.db import client as db_client
from backend.services import anti_edit_delete_service as aed
from backend.services import ghost_seen_v2
from backend.services import optional_traffic_service as controls


class _Result:
    def __init__(self, data):
        self.data = data


class _FakeBotSettingsDB:
    """Minimal PostgREST fake for ``bot_settings`` reads and writes."""

    def __init__(self, values: dict[str, str] | None = None, *, fail_write: bool = False):
        self.rows: dict[str, str] = dict(values or {})
        self.fail_write = fail_write
        self.writes: list[dict] = []
        self._op = None
        self._payload: dict | None = None
        self._key: str | None = None
        self._like: str | None = None
        self._limit: int | None = None
        self._single = False
        self._columns = ""

    def table(self, name):
        assert name == "bot_settings"
        self._op = None
        self._payload = None
        self._key = None
        self._like = None
        self._limit = None
        self._single = False
        return self

    def select(self, columns="*"):
        self._op = "select"
        self._columns = columns
        return self

    def eq(self, column, value):
        assert column == "key"
        self._key = value
        return self

    def like(self, column, pattern):
        assert column == "key"
        self._like = pattern.rstrip("%")
        return self

    def limit(self, value):
        self._limit = value
        return self

    def maybe_single(self):
        self._single = True
        return self

    def update(self, payload):
        self._op = "update"
        self._payload = dict(payload)
        return self

    def insert(self, payload):
        self._op = "insert"
        self._payload = dict(payload)
        return self

    def _write_bytes(self, payload: dict) -> int:
        return len(json.dumps(payload, separators=(",", ":")).encode("utf-8"))

    def execute(self):
        if self._op == "select":
            if self._like is not None:
                rows = [
                    {"key": key, "value": value}
                    for key, value in self.rows.items()
                    if key.startswith(self._like)
                ]
                return _Result(rows)
            key = self._key
            if key in self.rows:
                row = {"key": key, "value": self.rows[key]}
                if self._single:
                    return _Result(row)
                rows = [row]
            else:
                if self._single:
                    return _Result(None)
                rows = []
            if self._limit is not None:
                rows = rows[: self._limit]
            return _Result(rows)
        if self._op in ("update", "insert", "upsert"):
            if self.fail_write:
                raise RuntimeError("write refused")
            assert self._payload is not None
            key = self._key if self._op == "update" else self._payload["key"]
            assert key is not None
            self.rows[key] = self._payload["value"]
            self.writes.append({
                "op": self._op,
                "key": key,
                "bytes": self._write_bytes(self._payload),
                "payload": copy.deepcopy(self._payload),
            })
            return _Result([self._payload] if self._op in ("insert", "upsert") else [])
        raise AssertionError(self._op)


class _UpsertBotSettingsDB(_FakeBotSettingsDB):
    def upsert(self, payload, on_conflict=None):
        assert on_conflict == "key"
        self._op = "upsert"
        self._payload = dict(payload)
        self._key = payload.get("key")
        return self


def _store_fixture(monkeypatch):
    store = SimpleNamespace(docs={}, readable=True, writable=True, writes=[], attempts=0)

    async def read(key):
        if not store.readable:
            return None, False
        return store.docs.get(key), True

    async def write(key, value):
        store.attempts += 1
        if not store.writable:
            return False
        store.docs[key] = value
        store.writes.append((key, value))
        return True

    monkeypatch.setattr(db_client, "settings_document_state", read)
    monkeypatch.setattr(db_client, "settings_document_write", write)
    return store


def _bytes(value: str) -> int:
    return len(value.encode("utf-8"))


# ── generic bot_settings persistence ────────────────────────────────────────


def test_unchanged_setting_zero_writes_and_single_key_change_isolated():
    large_key = "ai_chat_interaction_requests:v1"
    large_value = json.dumps({
        "schema_version": 1,
        "requests": {
            f"req-{index:03d}": {"response_text": "x" * 4000}
            for index in range(70)
        },
    }, separators=(",", ":"))
    small_key = "ai_automatic_fallback:v1"
    small_value = '{"schema_version":1,"enabled":true}'
    db = _FakeBotSettingsDB({large_key: large_value, small_key: small_value})
    monkeypatch_ok = db_client.get_db
    try:
        db_client.get_db = lambda: db
        before_bytes = _bytes(large_value)

        assert db_client._bot_settings_put_sync(small_key, small_value) is True
        assert db.writes == [], "saving an unchanged value must not write"

        changed = '{"schema_version":1,"enabled":false}'
        assert db_client._bot_settings_put_sync(small_key, changed) is True
        assert len(db.writes) == 1
        assert db.writes[0]["key"] == small_key
        assert db.writes[0]["op"] == "update"
        assert db.writes[0]["bytes"] < 200
        assert db.rows[large_key] == large_value
        assert large_key not in json.dumps(db.writes[0]["payload"])
        print(
            f"BOT_SETTINGS large={before_bytes} writes=1 "
            f"single_key_bytes={db.writes[0]['bytes']}"
        )
    finally:
        db_client.get_db = monkeypatch_ok


def test_upsert_setting_skips_known_unchanged_value_and_isolates_change(monkeypatch):
    large_key = "ai_chat_interaction_requests:v1"
    large_value = "L" * 200_000
    small_key = "ai_automatic_fallback:v1"
    small_value = '{"schema_version":1,"enabled":true}'
    db = _UpsertBotSettingsDB({large_key: large_value, small_key: small_value})
    monkeypatch.setattr(db_client, "get_db", lambda: db)

    assert db_client._bot_settings_get_state_sync(small_key) == (small_value, True)
    assert db_client._bot_settings_put_sync(small_key, small_value) is True
    assert db.writes == [], "unchanged known value must not send an upsert"

    changed = '{"schema_version":1,"enabled":false}'
    assert db_client._bot_settings_put_sync(small_key, changed) is True
    assert len(db.writes) == 1
    assert db.writes[0]["op"] == "upsert"
    assert db.writes[0]["key"] == small_key
    assert db.writes[0]["bytes"] < 200
    assert db.rows[large_key] == large_value
    assert large_key not in json.dumps(db.writes[0]["payload"])

    assert db_client._bot_settings_put_sync(small_key, changed) is True
    assert len(db.writes) == 1, "repeating the written value must not resend it"
    print(
        f"BOT_SETTINGS_UPSERT large={len(large_value)} unchanged_writes=0 "
        f"changed_writes=1 changed_bytes={db.writes[0]['bytes']}"
    )


def test_bot_settings_write_failure_is_not_reported_as_success():
    db = _FakeBotSettingsDB({"key": "old"}, fail_write=True)
    original = db_client.get_db
    try:
        db_client.get_db = lambda: db
        assert db_client._bot_settings_put_sync("key", "new") is False
        assert db.rows["key"] == "old"
        assert db.writes == []
    finally:
        db_client.get_db = original


# ── legacy AED shards ───────────────────────────────────────────────────────


def _archive_row(index: int) -> dict:
    captured = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    return {
        "id": f"{index:016x}",
        "owner_id": 111,
        "chat_id": 222,
        "message_id": 10_000 + index,
        "kind": aed.KIND_SNAPSHOT,
        "category": aed.CATEGORY_TEXT,
        "has_caption": False,
        "captured_at": captured.isoformat(),
        "message_date": captured.isoformat(),
        "edited_at": None,
        "sender_id": 111,
        "out": True,
        "has_media": False,
        "body": f"stored body {index} " + "x" * 500,
        "media_type": None,
        "media_name": None,
        "media_size": None,
        "media_stored": False,
        "media_object": None,
        "recoverable": True,
        "recovered_from": None,
        "body_extra": "y" * 0,
    }


def _contiguous_shards(rows: list[dict]) -> list[list[dict]]:
    return [
        rows[index * aed.ROWS_PER_SHARD:(index + 1) * aed.ROWS_PER_SHARD]
        for index in range(aed.SHARD_COUNT)
    ]


def test_legacy_archive_append_rewrites_only_one_shard():
    rows = [_archive_row(index) for index in range(170)]
    keys = list(aed._SHARD_KEYS)
    stored = aed._split_shards(rows)
    assert all(len(shard) <= aed.ROWS_PER_SHARD for shard in stored)
    values = {
        key: json.dumps(shard, separators=(",", ":"), default=str)
        for key, shard in zip(keys, stored)
    }
    original_get_db = db_client.get_db
    db = _FakeBotSettingsDB(values)
    try:
        db_client.get_db = lambda: db

        # Re-saving the identical archive performs no writes at all.
        assert db_client._aed_save_shards_sync(keys, stored) is True
        assert db.writes == []

        new_row = _archive_row(999)
        new_rows = [new_row, *rows[: aed.MAX_ARCHIVE_ROWS - 1]]
        new_shards = aed._split_shards(new_rows)
        old_contiguous = _contiguous_shards(rows)
        new_contiguous = _contiguous_shards(new_rows)
        old_changed = [
            index for index in range(aed.SHARD_COUNT)
            if old_contiguous[index] != new_contiguous[index]
        ]
        old_bytes = sum(
            len(json.dumps({"value": json.dumps(new_contiguous[index], separators=(",", ":"), default=str)}, separators=(",", ":")).encode())
            for index in old_changed
        )

        assert db_client._aed_save_shards_sync(keys, new_shards) is True
        assert len(db.writes) == 1
        written = db.writes[0]
        assert written["op"] == "update"
        assert written["bytes"] < old_bytes
        loaded = db.rows
        # Restart-compatible: all rows decode from the shard documents.
        restored = []
        for key in keys:
            restored.extend(json.loads(loaded[key]))
        assert {row["id"] for row in restored} == {row["id"] for row in new_rows}
        print(
            f"AED_LEGACY rows=170 old_contiguous_changed_shards={len(old_changed)} "
            f"old_bytes={old_bytes} new_writes=1 new_bytes={written['bytes']}"
        )
    finally:
        db_client.get_db = original_get_db


# ── AI interaction registry ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_chat_interaction_noop_and_multi_field_single_write(monkeypatch):
    store = _store_fixture(monkeypatch)
    chat_interaction.reset_for_tests()
    try:
        record, error = await chat_interaction.register_request(
            owner_id=10, chat_id=20, message_id=30, mode="replace",
            prompt="question", display_prompt="question", show_question=False,
        )
        assert error == "" and record is not None
        rid = record["id"]
        text = "answer " * 7140
        assert await chat_interaction.update_request(
            rid, response_text=text, rendered_chunks=[text],
            sources=[{"title": "Source", "url": "https://example.com/a"}],
        ) is True
        after_large = len(store.writes)
        large_bytes = len(store.docs[chat_interaction.DOCUMENT_KEY].encode())
        assert large_bytes > 50_000

        # Repeating the identical update is a zero-write no-op.
        assert await chat_interaction.update_request(
            rid, response_text=text, rendered_chunks=[text],
            sources=[{"title": "Source", "url": "https://example.com/a"}],
        ) is True
        assert len(store.writes) == after_large

        # Two field changes in one logical call = ONE document write.
        assert await chat_interaction.update_request(
            rid, status="completed", closed=False,
        ) is True
        assert len(store.writes) == after_large + 1

        # Write failure keeps the in-memory state and reports False.
        before = store.docs[chat_interaction.DOCUMENT_KEY]
        store.writable = False
        assert await chat_interaction.update_request(rid, status="failed") is False
        assert (await chat_interaction.get_request(rid))["status"] == "completed"
        assert store.docs[chat_interaction.DOCUMENT_KEY] == before

        # Simulated restart reads the durable state unchanged.
        store.writable = True
        chat_interaction.reset_for_tests()
        await chat_interaction.load()
        restored = await chat_interaction.get_request(rid)
        assert restored["status"] == "completed"
        assert restored["response_text"] == text
        print(
            f"CHAT_INTERACTION doc_bytes={large_bytes} noop_writes=0 "
            f"noop_bytes_avoided={large_bytes} multi_field_writes=1"
        )
    finally:
        chat_interaction.reset_for_tests()


@pytest.mark.asyncio
async def test_edit_interaction_initial_state_uses_one_register_write(monkeypatch):
    store = _store_fixture(monkeypatch)
    chat_interaction.reset_for_tests()

    async def fake_send(*_args, **_kwargs):
        return SimpleNamespace(chat_id=20, id=777)

    async def fake_attach(*_args, **_kwargs):
        return None

    monkeypatch.setattr(chat_interaction, "_helper_client", lambda: object())
    monkeypatch.setattr(chat_interaction, "_send_helper_message", fake_send)
    monkeypatch.setattr(chat_interaction, "_attach_helper_session", fake_attach)
    try:
        attached = await chat_interaction.attach_edit_interaction(
            owner_id=10, chat_id=20, message_id=30,
            prompt="question", display_prompt="question", show_question=False,
            response_text="answer " * 4000,
            sources=[{"title": "Source", "url": "https://example.com/a"}],
            answer_message_id=30, client=object(),
        )
        assert attached is not None
        # register/edit_ready combined in one write, final completion in one.
        assert len(store.writes) == 2
        assert store.writes[0][0] == chat_interaction.DOCUMENT_KEY
        persisted = json.loads(store.docs[chat_interaction.DOCUMENT_KEY])
        record = persisted["requests"][attached["request_id"]]
        assert record["status"] == "completed"
        assert record["response_text"].startswith("answer ")
        assert record["helper_message_ids"] == [777]
        print(
            f"EDIT_INTERACTION documents_bytes={len(store.docs[chat_interaction.DOCUMENT_KEY].encode())} "
            f"writes=2 (was 3)"
        )
    finally:
        chat_interaction.reset_for_tests()


@pytest.mark.asyncio
async def test_chat_interaction_generated_companion_compacted_font_restart_and_legacy(monkeypatch):
    store = _store_fixture(monkeypatch)
    chat_interaction.reset_for_tests()
    from backend.services import settings_service

    monkeypatch.setattr(settings_service, "dashboard_font", lambda: "serif_bold")
    try:
        prompt = "Explain the release plan for the new helper feature in detail. " * 20
        body = chat_interaction.companion_text(
            prompt, chat_interaction.chat_modes.mode_label("edit")
        )
        caps = chat_interaction.optimistic_capabilities()
        record, error = await chat_interaction.register_request(
            owner_id=10, chat_id=20, message_id=30, mode="edit",
            prompt=prompt, display_prompt=prompt, show_question=False,
            capabilities=caps,
        )
        assert error == "" and record is not None
        rid = record["id"]
        answer = "A" * 8000
        assert await chat_interaction.update_request(
            rid, status="completed", companion_text=body,
            rendered_chunks=[body], response_text=answer, sources=[],
            capabilities=caps,
        ) is True

        stored_doc = store.docs[chat_interaction.DOCUMENT_KEY]
        raw = json.loads(stored_doc)["requests"][rid]
        assert "companion_text" not in raw
        assert "rendered_chunks" not in raw
        assert raw["companion_mode"] == "Default/Edit"
        assert raw["companion_font"] == "serif_bold"
        assert raw["response_text"] == answer
        assert raw["capabilities"] == caps

        explicit = copy.deepcopy(record)
        explicit.update({
            "status": "completed", "companion_text": body,
            "rendered_chunks": [body], "response_text": answer, "sources": [],
            "capabilities": caps,
        })
        legacy_doc = json.dumps(
            {"schema_version": 1, "requests": {rid: explicit}, "updated_at": "x"},
            separators=(",", ":"), sort_keys=True,
        )
        assert _bytes(stored_doc) < _bytes(legacy_doc)

        # The stored generation font is restored even if the dashboard font changes.
        monkeypatch.setattr(settings_service, "dashboard_font", lambda: "default")
        restored = await chat_interaction.get_request(rid)
        assert restored["companion_text"] == body
        assert restored["rendered_chunks"] == [body]
        assert restored["response_text"] == answer
        assert restored["capabilities"] == caps

        # Restart preserves the reconstructed data; an identical update writes nothing.
        chat_interaction.reset_for_tests()
        await chat_interaction.load()
        restarted = await chat_interaction.get_request(rid)
        assert restarted["companion_text"] == body
        assert restarted["rendered_chunks"] == [body]
        assert restarted["response_text"] == answer
        writes_before = len(store.writes)
        assert await chat_interaction.update_request(
            rid, status="completed", response_text=answer,
        ) is True
        assert len(store.writes) == writes_before

        # A failed write does not change local persisted-state assumptions.
        store.writable = False
        assert await chat_interaction.update_request(rid, status="failed") is False
        assert (await chat_interaction.get_request(rid))["status"] == "completed"
        store.writable = True

        # Legacy explicit companion_text documents remain readable unchanged.
        legacy_record = copy.deepcopy(explicit)
        legacy_record["id"] = rid
        legacy_object = {
            "schema_version": 1, "updated_at": "x",
            "requests": {rid: legacy_record},
        }
        store.docs[chat_interaction.DOCUMENT_KEY] = json.dumps(
            legacy_object, separators=(",", ":"), sort_keys=True,
        )
        chat_interaction.reset_for_tests()
        await chat_interaction.load()
        old_reader = await chat_interaction.get_request(rid)
        assert old_reader["companion_text"] == body
        assert old_reader["rendered_chunks"] == [body]
        assert old_reader["response_text"] == answer
        print(
            f"INTERACTION_COMPANION stored_bytes={_bytes(stored_doc)} "
            f"explicit_bytes={_bytes(legacy_doc)}"
        )
    finally:
        chat_interaction.reset_for_tests()


# ── model maintenance ───────────────────────────────────────────────────────


def _maintenance_document(clock: datetime) -> str:
    state = mm.default_state("UTC")
    state["updated_at"] = clock.isoformat()
    state["jobs"]["model_refresh"]["enabled"] = True
    state["jobs"]["model_refresh"]["next_execution_at"] = (
        clock.replace(hour=18, minute=0, second=0, microsecond=0).isoformat()
    )
    catalog = {}
    for index in range(260):
        model_id = f"openrouter/model-{index:04d}"
        catalog[model_id] = {
            "name": f"Model display name {index:04d} " + "n" * 80,
            "context_length": 8192,
            "is_free": bool(index % 2),
            "capabilities": ["chat", "tools"],
        }
    state["catalogs"] = {
        "openrouter": {
            "models": [f"openrouter/model-{index:04d}" for index in range(260)],
            "metadata": catalog,
        },
    }
    document = {**state, "schema_version": mm.SCHEMA_VERSION}
    return json.dumps(document, separators=(",", ":"), sort_keys=True, default=str)


@pytest.mark.asyncio
async def test_maintenance_unchanged_large_state_zero_writes_and_restart(monkeypatch):
    store = _store_fixture(monkeypatch)
    clock = {"now": datetime(2026, 1, 3, 12, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(mm, "_now", lambda: clock["now"])
    monkeypatch.setattr(mm, "_pm", lambda: None)
    monkeypatch.setattr(mm.ModelMaintenanceService, "_configured_provider_names", lambda self: set())
    mm.reset_for_tests()
    try:
        raw = _maintenance_document(clock["now"])
        store.docs[mm.DOCUMENT_KEY] = raw
        doc_bytes = len(raw.encode("utf-8"))
        assert doc_bytes > 50_000

        service = mm.get_service()
        await service.load()
        assert store.writes == []

        job = service.job("model_refresh")
        # Saving the exact same enabled/schedule state writes nothing.
        ok, _ = await service.update_job(
            "model_refresh", enabled=job["enabled"], schedule=job["schedule"],
        )
        assert ok is True
        assert store.writes == []
        await service._persist_locked()
        # Legacy combined document migrates the catalog section once.
        assert len(store.writes) == 1
        assert store.writes[0][0] == mm.CATALOGS_DOCUMENT_KEY
        catalog_bytes = len(store.writes[0][1].encode("utf-8"))
        catalog_saved = store.writes[0][1]

        changed = {"kind": "hours", "every": 12, "timezone": "UTC"}
        ok, _ = await service.update_job("model_refresh", schedule=changed)
        assert ok is True and len(store.writes) == 2
        assert store.writes[1][0] == mm.DOCUMENT_KEY
        changed_bytes = len(store.writes[1][1].encode("utf-8"))
        runtime_after_migration = json.loads(store.writes[1][1])
        assert "catalogs" not in runtime_after_migration
        assert "openrouter/model-0000" not in store.writes[1][1]
        assert changed_bytes < 2_000
        assert store.docs[mm.CATALOGS_DOCUMENT_KEY] == catalog_saved
        # Repeating a no-op maintenance operation does not retransmit it.
        ok, _ = await service.update_job("model_refresh", schedule=changed)
        assert ok is True and len(store.writes) == 2
        await service.take_due(clock["now"])
        assert len(store.writes) == 2

        payload = {
            "success": True,
            "partial": False,
            "snapshot_saved": True,
            "tested_at": clock["now"].isoformat(),
            "providers": [],
            "models": [],
            "summary": {"total": 1, "available": 1},
            "results": [{
                "provider": "openrouter", "model": "openrouter/model-0000",
                "status": "AVAILABLE",
            }],
        }
        first = await service.record_test_payload(payload, source="panel", persist_artifacts=False)
        writes_after = len(store.writes)
        second = await service.record_test_payload(payload, source="panel", persist_artifacts=False)
        assert first == second
        assert writes_after == 3 and len(store.writes) == writes_after
        assert store.writes[-1][0] == mm.DOCUMENT_KEY
        assert "catalogs" not in json.loads(store.writes[-1][1])

        # Failed write rolls back the changed setting.
        store.writable = False
        ok, _ = await service.update_job(
            "model_refresh", schedule={"kind": "hours", "every": 15, "timezone": "UTC"},
        )
        assert ok is False
        assert service.job("model_refresh")["schedule"]["every"] == 12
        store.writable = True
        ok, _ = await service.update_job(
            "model_refresh", schedule={"kind": "hours", "every": 15, "timezone": "UTC"},
        )
        assert ok is True
        assert store.writes[-1][0] == mm.DOCUMENT_KEY

        # Restart preserves both schedule/result and makes the loaded state a no-op.
        before_restart = service.snapshot()
        mm.reset_for_tests()
        loaded = await mm.load()
        restored = mm.get_service().snapshot()
        assert restored["jobs"]["model_refresh"]["schedule"]["every"] == 15
        assert restored["jobs"]["model_testing"]["last_result"] == before_restart["jobs"]["model_testing"]["last_result"]
        assert restored["catalogs"]["openrouter"]["models"] == before_restart["catalogs"]["openrouter"]["models"]
        writes_before_noop = len(store.writes)
        await service._persist_locked()
        assert len(store.writes) == writes_before_noop
        print(
            f"MAINTENANCE legacy_doc_bytes={doc_bytes} unchanged_writes=0 "
            f"migration_catalog_bytes={catalog_bytes} "
            f"runtime_state_bytes={changed_bytes} "
            f"repeat_operation_writes=0"
        )
    finally:
        mm.reset_for_tests()


@pytest.mark.asyncio
async def test_maintenance_available_expiry_compacted_restored_and_failure_retry(monkeypatch):
    store = _store_fixture(monkeypatch)
    clock = {"now": datetime(2026, 2, 3, 12, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(mm, "_now", lambda: clock["now"])
    monkeypatch.setattr(mm, "_pm", lambda: None)
    monkeypatch.setattr(
        mm.ModelMaintenanceService, "_configured_provider_names", lambda self: set()
    )
    mm.reset_for_tests()
    try:
        service = mm.get_service()
        await service.ensure_loaded()
        now = clock["now"]
        async with service._lock:
            for index in range(80):
                service._record_health_success_locked(
                    "openrouter", f"model-{index:03d}", now,
                )
        store.writes.clear()
        assert await service._persist_locked() is True
        assert len(store.writes) == 1
        payload = store.writes[0][1]
        raw = json.loads(payload)
        entries = raw["testing_policy"]["models"]["openrouter"]
        assert len(entries) == 80
        assert all("expires_at" not in entry for entry in entries.values())

        expanded = copy.deepcopy(raw)
        expected_expiry = mm._iso(now + timedelta(seconds=mm.MODEL_SUCCESS_TTL_SECONDS))
        for entry in expanded["testing_policy"]["models"]["openrouter"].values():
            entry["expires_at"] = expected_expiry
        expanded_payload = json.dumps(
            expanded, separators=(",", ":"), sort_keys=True, default=str
        )
        assert _bytes(payload) < _bytes(expanded_payload)

        health = service.snapshot()["testing_policy"]["models"]["openrouter"]["model-000"]
        assert health["status"] == "AVAILABLE"
        assert health["last_tested_at"] == mm._iso(now)
        assert health["expires_at"] == expected_expiry

        # Unchanged logical state writes nothing.
        assert await service._persist_locked() is True
        assert len(store.writes) == 1

        # A failed write keeps the old persisted assumption; the retry lands.
        store.writable = False
        async with service._lock:
            service._record_health_success_locked(
                "openrouter", "model-extra", clock["now"],
            )
        assert await service._persist_locked() is False
        assert len(store.writes) == 1
        store.writable = True
        assert await service._persist_locked() is True
        assert len(store.writes) == 2
        retried = json.loads(store.writes[-1][1])
        assert "model-extra" in retried["testing_policy"]["models"]["openrouter"]
        assert "expires_at" not in retried["testing_policy"]["models"]["openrouter"]["model-extra"]

        # Restart restores the derived expiry and does not rewrite.
        mm.reset_for_tests()
        await mm.load()
        restarted = mm.get_service().snapshot()
        extra = restarted["testing_policy"]["models"]["openrouter"]["model-extra"]
        assert extra["status"] == "AVAILABLE"
        assert extra["expires_at"] == mm._iso(
            clock["now"] + timedelta(seconds=mm.MODEL_SUCCESS_TTL_SECONDS)
        )
        writes_before = len(store.writes)
        await mm.get_service()._persist_locked()
        assert len(store.writes) == writes_before

        # Legacy explicit expires_at values are preserved exactly on load.
        legacy = mm.default_state("UTC")
        legacy["testing_policy"]["models"] = {
            "openrouter": {
                "legacy": {
                    "status": "AVAILABLE",
                    "last_tested_at": mm._iso(now),
                    "expires_at": mm._iso(now + timedelta(seconds=100)),
                },
            },
        }
        store.docs[mm.DOCUMENT_KEY] = json.dumps(
            {**legacy, "schema_version": mm.SCHEMA_VERSION},
            separators=(",", ":"), sort_keys=True, default=str,
        )
        mm.reset_for_tests()
        await mm.load()
        loaded_legacy = mm.get_service().snapshot()
        assert loaded_legacy["testing_policy"]["models"]["openrouter"]["legacy"]["expires_at"] == (
            mm._iso(now + timedelta(seconds=100))
        )
        print(
            f"MAINTENANCE_EXPIRY compact_bytes={_bytes(payload)} "
            f"expanded_bytes={_bytes(expanded_payload)} writes=2"
        )
    finally:
        mm.reset_for_tests()


# ── test snapshot ───────────────────────────────────────────────────────────


def _snapshot_payload(status: str = "AVAILABLE") -> dict:
    models = [
        {
            "id": f"model-{index:03d}", "name": f"Model {index:03d}",
            "provider": "groq", "context_length": 8192, "is_free": index % 2 == 0,
        }
        for index in range(140)
    ]
    results = [
        {
            "provider": "groq", "model": f"model-{index:03d}",
            "display_name": "Groq", "icon": "◇", "status": status,
            "error": None if status == "AVAILABLE" else "rate limited " + "r" * 40,
            "latency_s": 0.12, "http_status": 200 if status == "AVAILABLE" else 429,
            "retry_after": None, "error_type": None, "provider_code": None,
            "finish_reason": "stop", "is_free": index % 2 == 0,
            "tested_at": "2026-12-29T12:00:00+00:00",
        }
        for index in range(140)
    ]
    return {
        "success": True,
        "partial": False,
        "tested_at": "2026-12-29T12:00:00+00:00",
        "providers": [{
            "name": "groq", "display_name": "Groq", "icon": "◇",
            "has_key": True, "validated": True, "default_model": "model-000",
            "capability_kind": "chat",
        }],
        "models": models,
        "results": results,
        "summary": {},
    }


@pytest.mark.asyncio
async def test_snapshot_compact_encoding_sizes_and_wraps(monkeypatch):
    store = _store_fixture(monkeypatch)
    ts._last_snapshot_write = None
    built = ts.build_snapshot(_snapshot_payload())
    legacy_doc = ts._dump(built)
    legacy_wrapped = json.dumps(
        {"key": ts.SNAPSHOT_KEY, "value": legacy_doc, "value_type": "str"},
        separators=(",", ":"),
    )

    assert await ts.save_snapshot(built) is True
    assert len(store.writes) == 1
    compact_doc = store.writes[0][1]
    compact_wrapped = json.dumps(
        {"key": ts.SNAPSHOT_KEY, "value": compact_doc, "value_type": "str"},
        separators=(",", ":"),
    )

    legacy_bytes = _bytes(legacy_doc)
    compact_bytes = _bytes(compact_doc)
    assert compact_bytes < legacy_bytes
    assert _bytes(compact_wrapped) < _bytes(legacy_wrapped)
    assert len(json.loads(compact_doc)["results"]) == 140
    assert await ts.load_snapshot() == ts.SnapshotLoad(ts.STATE_OK, built)
    assert await ts.save_snapshot(ts.build_snapshot(_snapshot_payload())) is True
    assert len(store.writes) == 1

    print(
        f"SNAPSHOT compact_doc_before={legacy_bytes} after={compact_bytes} "
        f"wrapped_before={_bytes(legacy_wrapped)} "
        f"wrapped_after={_bytes(compact_wrapped)} writes=1 repeat_writes=0"
    )


@pytest.mark.asyncio
async def test_repeated_snapshot_no_write_and_change_writes_once(monkeypatch):
    store = _store_fixture(monkeypatch)
    ts._last_snapshot_write = None
    first = ts.build_snapshot(_snapshot_payload())
    assert await ts.save_snapshot(first) is True
    assert len(store.writes) == 1
    payload_bytes = len(store.writes[0][1].encode("utf-8"))
    assert payload_bytes > 15_000

    # Same logical snapshot rebuilt with a new created_at is not resent.
    second = ts.build_snapshot(_snapshot_payload())
    assert await ts.save_snapshot(second) is True
    assert len(store.writes) == 1

    changed = ts.build_snapshot(_snapshot_payload(status="RATE_LIMITED"))
    assert await ts.save_snapshot(changed) is True
    assert len(store.writes) == 2

    # Failed write is reported and not cached; the retry lands.
    failed = ts.build_snapshot(_snapshot_payload(status="INVALID_MODEL"))
    store.writable = False
    assert await ts.save_snapshot(failed) is False
    assert len(store.writes) == 2
    store.writable = True
    assert await ts.save_snapshot(failed) is True
    assert len(store.writes) == 3

    # Restart-compatible document still loads the latest complete snapshot.
    ts._last_snapshot_write = None
    loaded = await ts.load_snapshot()
    assert loaded.ok is True
    assert loaded.snapshot["results"][0]["status"] == "INVALID_MODEL"
    print(
        f"SNAPSHOT payload_bytes={payload_bytes} repeat_writes=0 "
        f"changed_writes=1 retry_writes=1"
    )


@pytest.mark.asyncio
async def test_ghost_seen_unchanged_allowed_list_does_not_write(monkeypatch):
    db = _FakeBotSettingsDB({"ghost_seen_allowed_chats": "[123]"})
    original_get_db = db_client.get_db
    try:
        monkeypatch.setattr(db_client, "get_db", lambda: db)
        ghost_seen_v2.reset_allowed_chats()
        assert await ghost_seen_v2.allow_chat_and_persist(123) is True
        assert db.writes == []
        assert await ghost_seen_v2.allow_chat_and_persist(456) is True
        assert len(db.writes) == 1
        assert db.rows["ghost_seen_allowed_chats"] == "[123, 456]"
    finally:
        ghost_seen_v2.reset_allowed_chats()
        db_client.get_db = original_get_db


# ── small durable settings ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_small_settings_unchanged_toggles_do_not_write(monkeypatch):
    store = _store_fixture(monkeypatch)
    monkeypatch.setattr(fallback_settings, "apply_to_runtime", lambda *_a, **_k: None)
    fallback_settings.reset_for_tests()
    try:
        ok, _ = await fallback_settings.update(
            enabled=True, failure_threshold=5, quarantine_seconds=600,
        )
        assert ok is True and store.writes == []
        ok, _ = await fallback_settings.update(
            enabled=False, failure_threshold=5, quarantine_seconds=600,
        )
        assert ok is True and len(store.writes) == 1
        fallback_bytes = len(store.writes[0][1].encode("utf-8"))
        ok, _ = await fallback_settings.update(enabled=False)
        assert ok is True and len(store.writes) == 1

        store.writable = False
        ok, _ = await fallback_settings.update(failure_threshold=7)
        assert ok is False and fallback_settings.current()["failure_threshold"] == 5
        assert len(store.writes) == 1
        store.writable = True
        ok, _ = await fallback_settings.update(failure_threshold=7)
        assert ok is True and len(store.writes) == 2
        fallback_settings.reset_for_tests()
        restored = await fallback_settings.load()
        assert restored == {
            "enabled": False, "failure_threshold": 7, "quarantine_seconds": 600,
        }

        controls.reset_for_tests()
        await controls.refresh()
        writes_before = len(store.writes)
        ok, _ = await controls.set_enabled("dashboard_reads", False)
        assert ok is True and len(store.writes) == writes_before
        ok, _ = await controls.set_enabled("dashboard_reads", True)
        assert ok is True and len(store.writes) == writes_before + 1
        ok, _ = await controls.set_enabled("dashboard_reads", True)
        assert ok is True and len(store.writes) == writes_before + 1
        control_bytes = len(store.writes[-1][1].encode("utf-8"))
        controls.reset_for_tests()
        await controls.refresh()
        assert controls.is_enabled("dashboard_reads") is True
        print(
            f"SMALL_SETTINGS fallback_bytes={fallback_bytes} "
            f"control_bytes={control_bytes} unchanged_writes=0"
        )
    finally:
        fallback_settings.reset_for_tests()
        controls.reset_for_tests()


@pytest.mark.asyncio
async def test_maintenance_runtime_bounds_embedded_cooldown_snapshots(monkeypatch):
    store = _store_fixture(monkeypatch)
    clock = {"now": datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(mm, "_now", lambda: clock["now"])
    monkeypatch.setattr(mm, "_pm", lambda: None)
    mm.reset_for_tests()
    try:
        service = mm.get_service()
        await service.ensure_loaded()
        until = (clock["now"] + timedelta(seconds=600)).isoformat()
        waiting = [
            {
                "provider": "openrouter",
                "model": f"vendor/model-name-{index:03d}",
                "until": until,
                "reason": "rate_limited",
            }
            for index in range(160)
        ]
        async with service._lock:
            service._state["model_waits"]["openrouter"] = {
                item["model"]: {"until": until, "reason": "rate_limited"}
                for item in waiting
            }
        await service._record_job_result(
            "model_testing",
            {"ok": True, "waiting_for_cooldown": copy.deepcopy(waiting)},
            clock["now"],
        )
        payload = store.writes[-1][1]
        new_bytes = len(payload.encode("utf-8"))
        persisted = json.loads(payload)
        stored_result = persisted["jobs"]["model_testing"]["last_result"]
        assert len(stored_result["waiting_for_cooldown"]) == mm.MAX_STORED_WAITING
        assert stored_result["waiting_for_cooldown_count"] == 160
        assert len(persisted["model_waits"]["openrouter"]) == 160

        # Same runtime state as it would have been serialized before compaction.
        full_document = copy.deepcopy(persisted)
        full_document["jobs"]["model_testing"]["last_result"][
            "waiting_for_cooldown"
        ] = waiting
        full_document["jobs"]["model_testing"]["last_result"].pop(
            "waiting_for_cooldown_count", None
        )
        old_bytes = len(
            json.dumps(
                full_document, separators=(",", ":"), sort_keys=True
            ).encode("utf-8")
        )
        assert old_bytes - new_bytes > 15_000
        print(
            f"MAINTENANCE_COOLDOWN_SNAPSHOT waiting=160 old_bytes={old_bytes} "
            f"new_bytes={new_bytes} saved_bytes={old_bytes - new_bytes}"
        )
    finally:
        mm.reset_for_tests()


@pytest.mark.parametrize("wait_count", [60, 100])
@pytest.mark.asyncio
async def test_maintenance_recovery_summary_is_not_duplicated_in_runtime_write(
    monkeypatch, wait_count
):
    store = _store_fixture(monkeypatch)
    clock_now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(mm, "_now", lambda: clock_now)
    monkeypatch.setattr(mm, "_pm", lambda: None)
    mm.reset_for_tests()
    try:
        service = mm.get_service()
        await service.ensure_loaded()
        until = (clock_now + timedelta(seconds=600)).isoformat()
        waiting = [
            {
                "provider": "openrouter",
                "model": f"vendor/model-name-{index:03d}",
                "until": until,
                "reason": "rate_limited",
            }
            for index in range(wait_count)
        ]
        auth_failures = [
            {"provider": "openrouter", "model": f"bad-{index:03d}", "reason": "auth_failed"}
            for index in range(45)
        ]
        async with service._lock:
            service._state["model_waits"]["openrouter"] = {
                item["model"]: {"until": until, "reason": "rate_limited"}
                for item in waiting
            }
        result = {
            "ok": True,
            "partial": True,
            "workflow": ["provider_update", "model_refresh", "model_testing", "pool_update"],
            "recovery_status": "waiting_cooldown",
            "steps": {
                "provider_update": {
                    "ok": True,
                    "waiting_for_cooldown": copy.deepcopy(waiting),
                    "auth_failures": copy.deepcopy(auth_failures),
                },
                "model_refresh": {
                    "ok": True,
                    "waiting_for_cooldown": copy.deepcopy(waiting),
                },
                "model_testing": {
                    "ok": True,
                    "passed": 1,
                    "waiting_for_cooldown": copy.deepcopy(waiting),
                },
            },
        }
        await service._record_job_result(
            "combined",
            result,
            clock_now,
            consumed=["provider_update", "model_refresh", "model_testing"],
            recovery=True,
        )
        new_runtime = store.docs[mm.DOCUMENT_KEY]
        new_parsed = json.loads(new_runtime)
        old_parsed = copy.deepcopy(new_parsed)
        # Base behavior stored the same compacted combined result in both places.
        old_parsed["last_recovery"] = copy.deepcopy(
            old_parsed["jobs"]["combined"]["last_result"]
        )
        old_runtime = json.dumps(old_parsed, separators=(",", ":"), sort_keys=True)

        def _body(document: str) -> int:
            return _bytes(json.dumps(
                {"key": mm.DOCUMENT_KEY, "value": document, "value_type": "str"},
                separators=(",", ":"),
            ))

        old_runtime_bytes = _bytes(old_runtime)
        new_runtime_bytes = _bytes(new_runtime)
        old_body_bytes = _body(old_runtime)
        new_body_bytes = _body(new_runtime)
        assert new_runtime_bytes < old_runtime_bytes
        assert new_body_bytes < old_body_bytes
        assert len(new_parsed["model_waits"]["openrouter"]) == wait_count
        provider_result = new_parsed["jobs"]["provider_update"]["last_result"]
        assert len(provider_result["waiting_for_cooldown"]) == mm.MAX_STORED_WAITING
        assert provider_result["waiting_for_cooldown_count"] == wait_count
        assert len(provider_result["auth_failures"]) == mm.MAX_REPORT_PROVIDERS
        combined_result = new_parsed["jobs"]["combined"]["last_result"]
        for step_name in ("provider_update", "model_refresh", "model_testing"):
            step = combined_result["steps"][step_name]
            assert len(step["waiting_for_cooldown"]) == mm.MAX_STORED_WAITING
            assert step["waiting_for_cooldown_count"] == wait_count
        recovery = new_parsed["last_recovery"]
        assert "waiting_for_cooldown" not in recovery["steps"]["model_testing"]
        assert recovery["steps"]["model_testing"]["waiting_for_cooldown_count"] == wait_count
        assert recovery["steps"]["provider_update"]["auth_failures_count"] == 45
        print(
            f"MAINTENANCE_RECOVERY_DEDUP waits={wait_count} "
            f"runtime_old={old_runtime_bytes} runtime_new={new_runtime_bytes} "
            f"body_old={old_body_bytes} body_new={new_body_bytes}"
        )
    finally:
        mm.reset_for_tests()


def _production_like_refresh_result(provider_count: int = 16, models: int = 6):
    until = "2026-12-29T12:10:00+00:00"
    entries = []
    skipped = []
    added = []
    for index in range(provider_count):
        provider = f"provider-{index:02d}"
        model_ids = [f"{provider}/model-{j}" for j in range(models)]
        added.extend(f"{provider}:{model_id}" for model_id in model_ids)
        entries.append(
            {
                "provider": provider,
                "display_name": f"Provider {index:02d}",
                "status": "ok",
                "ok": True,
                "discovered": len(model_ids),
                "added": list(model_ids),
                "removed": [],
                "returned": [],
                "metadata_changed": [],
                "preserved_last_known_good": False,
                "recovered": False,
                "recovery_status": "healthy",
            }
        )
        if index < 6:
            skipped.append(
                {
                    "provider": f"cooldown-{index:02d}",
                    "display_name": f"Cooldown {index:02d}",
                    "status": "skipped",
                    "ok": False,
                    "skipped": True,
                    "reason": "rate_limited",
                    "kind": "waiting",
                    "waiting": True,
                    "until": until,
                    "discovered": 0,
                    "recovery_status": "waiting_cooldown",
                }
            )
    return {
        "ok": True,
        "partial": True,
        "manual": True,
        "summary": {
            "providers_checked": provider_count,
            "providers_skipped": len(skipped),
            "providers_failed": 0,
            "discovered": provider_count * models,
            "added": len(added),
            "removed": 0,
            "returned": 0,
            "metadata_changed": 0,
        },
        "providers": entries,
        "added": added,
        "removed": [],
        "returned": [],
        "metadata_changed": [],
        "waiting_for_cooldown": [
            {
                "provider": f"cooldown-{index:02d}",
                "model": "*",
                "kind": "waiting",
                "until": until,
                "reason": "rate_limited",
            }
            for index in range(6)
        ],
        "partial_failures": [],
        "skipped_providers": skipped,
        "recovered": [],
    }


def _production_like_testing_result(provider_count: int = 16):
    providers = [
        {
            "provider": f"provider-{index:02d}",
            "display_name": f"Provider {index:02d}",
            "status": "available",
            "validated": True,
        }
        for index in range(provider_count)
    ]
    skipped = [
        {
            "provider": f"cooldown-{index:02d}",
            "display_name": f"Cooldown {index:02d}",
            "status": "skipped",
            "ok": False,
            "skipped": True,
            "reason": "rate_limited",
            "kind": "waiting",
            "waiting": True,
            "until": "2026-12-29T12:10:00+00:00",
            "discovered": 0,
        }
        for index in range(6)
    ]
    summary = {
        "discovered": 96,
        "tested": 96,
        "passed": 90,
        "failed": 6,
        "skipped": 6,
        "not_configured": 0,
        "not_attempted": 0,
        "rate_limited": 6,
        "invalid": 0,
        "auth_error": 0,
        "insufficient_credits": 0,
        "partial": False,
        "providers_skipped": 6,
        "waiting_count": 6,
        "recovered_count": 0,
        "recovery_status": "waiting_cooldown",
    }
    return {
        "ok": True,
        **summary,
        "providers": providers,
        "waiting_for_cooldown": [
            {
                "provider": "provider-00",
                "model": f"provider-00/model-{index}",
                "until": "2026-12-29T12:10:00+00:00",
                "reason": "rate_limited",
            }
            for index in range(6)
        ],
        "partial_failures": [
            {
                "provider": "provider-00",
                "failed": 1,
                "reasons": ["RATE_LIMITED"],
            }
        ],
        "auth_failures": [],
        "recovered": [],
        "skipped_providers": skipped,
        "pool_updated": True,
        "snapshot_saved": True,
        "summary": dict(summary),
    }


@pytest.mark.asyncio
async def test_maintenance_result_compaction_measurement_with_cooldown_snapshot(monkeypatch):
    store = _store_fixture(monkeypatch)
    clock_now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(mm, "_now", lambda: clock_now)
    monkeypatch.setattr(mm, "_pm", lambda: None)
    mm.reset_for_tests()
    try:
        service = mm.get_service()
        await service.ensure_loaded()
        until = (clock_now + timedelta(seconds=600)).isoformat()
        async with service._lock:
            service._state["model_waits"]["openrouter"] = {
                f"vendor/model-name-{index:03d}": {
                    "until": until,
                    "reason": "rate_limited",
                }
                for index in range(160)
            }
        refresh = _production_like_refresh_result()
        testing = _production_like_testing_result()
        await service._record_job_result("model_refresh", refresh, clock_now)
        await service._record_job_result("model_testing", testing, clock_now)
        new_runtime = store.docs[mm.DOCUMENT_KEY]
        new_parsed = json.loads(new_runtime)
        stored_refresh = new_parsed["jobs"]["model_refresh"]["last_result"]
        stored_testing = new_parsed["jobs"]["model_testing"]["last_result"]
        assert "added" not in stored_refresh["providers"][0]
        assert "display_name" not in stored_refresh["skipped_providers"][0]
        assert "summary" not in stored_testing
        assert stored_testing["providers"] == [
            {"provider": f"provider-{index:02d}", "status": "available", "validated": True}
            for index in range(16)
        ]
        assert "display_name" not in stored_testing["skipped_providers"][0]

        # Rebuild the pre-compaction document shape for a like-for-like size.
        old_parsed = copy.deepcopy(new_parsed)
        old_parsed["jobs"]["model_refresh"]["last_result"] = copy.deepcopy(refresh)
        old_parsed["jobs"]["model_testing"]["last_result"] = copy.deepcopy(testing)
        old_runtime = json.dumps(old_parsed, separators=(",", ":"), sort_keys=True)
        new_runtime_sorted = json.dumps(new_parsed, separators=(",", ":"), sort_keys=True)

        def _body(document: str) -> int:
            return _bytes(json.dumps(
                {"key": mm.DOCUMENT_KEY, "value": document, "value_type": "str"},
                separators=(",", ":"),
            ))

        old_runtime_bytes = _bytes(old_runtime)
        new_runtime_bytes = _bytes(new_runtime_sorted)
        old_body_bytes = _body(old_runtime)
        new_body_bytes = _body(new_runtime_sorted)
        assert new_runtime_bytes < old_runtime_bytes
        assert new_body_bytes < old_body_bytes
        assert len(new_parsed["model_waits"]["openrouter"]) == 160
        print(
            f"MAINTENANCE_RESULT_COMPACTION old_doc={old_runtime_bytes} "
            f"new_doc={new_runtime_bytes} saved_doc={old_runtime_bytes - new_runtime_bytes} "
            f"old_body={old_body_bytes} new_body={new_body_bytes} "
            f"saved_body={old_body_bytes - new_body_bytes} "
            f"refresh_result_old={_bytes(json.dumps(refresh, separators=(',', ':'), sort_keys=True))} "
            f"refresh_result_new={_bytes(json.dumps(stored_refresh, separators=(',', ':'), sort_keys=True))} "
            f"testing_result_old={_bytes(json.dumps(testing, separators=(',', ':'), sort_keys=True))} "
            f"testing_result_new={_bytes(json.dumps(stored_testing, separators=(',', ':'), sort_keys=True))}"
        )
    finally:
        mm.reset_for_tests()
