"""Focused regressions for the bounded bio_state read cache."""
from __future__ import annotations

import copy
import threading
from types import SimpleNamespace

import pytest

from backend.db import client as db_client

OWNER = 4242


class _Result:
    def __init__(self, data):
        self.data = data


class _FakeQuery:
    def __init__(self, db, table):
        self._db = db
        self._table = table
        self._op = None
        self._payload = None
        self._filters = []
        self._single = False

    def select(self, *args, **kwargs):
        self._op = "select"
        return self

    def update(self, payload):
        self._op = "update"
        self._payload = payload
        return self

    def insert(self, payload):
        self._op = "insert"
        self._payload = payload
        return self

    def eq(self, key, value):
        self._filters.append((key, value))
        return self

    def maybe_single(self):
        self._single = True
        return self

    def _owner(self):
        for key, value in self._filters:
            if key == "owner_id":
                return value
        return None

    def execute(self):
        db = self._db
        db.calls.append((self._table, self._op))
        if db.fail:
            raise RuntimeError("database unavailable")
        owner = self._owner()
        rows = db.tables[self._table]
        if self._op == "select":
            if self._table == "bio_state" and db.select_hook is not None:
                return _Result(db.select_hook(owner))
            row = rows.get(owner)
            return _Result(copy.deepcopy(row) if row is not None else None)
        if self._op == "update":
            if self._table == "bio_state" and db.update_error is not None:
                error, db.update_error = db.update_error, None
                raise error
            row = rows.get(owner)
            if row is not None:
                row.update(copy.deepcopy(self._payload))
            return _Result([copy.deepcopy(row)] if row is not None else [])
        if self._op == "insert":
            if self._table == "bio_state" and db.insert_error is not None:
                error, db.insert_error = db.insert_error, None
                raise error
            insert_owner = self._payload.get("owner_id")
            rows[insert_owner] = copy.deepcopy(self._payload)
            return _Result([copy.deepcopy(self._payload)])
        raise AssertionError(f"unexpected operation {self._op}")


class _FakeDB:
    def __init__(self, *, bio_row=None, username_row=None):
        self.tables = {"bio_state": {}, "username_state": {}}
        if bio_row is not None:
            self.tables["bio_state"][OWNER] = copy.deepcopy(bio_row)
        if username_row is not None:
            self.tables["username_state"][OWNER] = copy.deepcopy(username_row)
        self.calls = []
        self.fail = False
        self.update_error = None
        self.insert_error = None
        self.select_hook = None

    def table(self, name):
        return _FakeQuery(self, name)

    def count(self, table, op):
        return sum(1 for name, operation in self.calls if name == table and operation == op)


@pytest.fixture(autouse=True)
def _isolate_bio_cache():
    db_client.reset_bio_state_cache()
    db_client._fallback["bio_state"] = {}
    db_client.reset_username_state_cache_for_tests()
    yield
    db_client.reset_bio_state_cache()
    db_client._fallback["bio_state"] = {}
    db_client.reset_username_state_cache_for_tests()


def _bio_row(**overrides):
    row = {
        "owner_id": OWNER,
        "template": "template",
        "mood": "mood",
        "custom_text": "",
        "is_active": True,
        "last_bio": "old",
    }
    row.update(overrides)
    return row


@pytest.mark.asyncio
async def test_cache_hit_avoids_repeated_bio_state_reads(monkeypatch):
    fake = _FakeDB(bio_row=_bio_row())
    monkeypatch.setattr(db_client, "get_db", lambda: fake)

    first = await db_client.get_bio_state(OWNER)
    first["last_bio"] = "caller mutation"
    second = await db_client.get_bio_state(OWNER)
    third = await db_client.get_or_create_bio_state(OWNER)

    assert second == _bio_row()
    assert third == _bio_row()
    assert fake.count("bio_state", "select") == 1


@pytest.mark.asyncio
async def test_cache_expires_after_ttl(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(
        db_client, "time", SimpleNamespace(monotonic=lambda: clock["now"])
    )
    fake = _FakeDB(bio_row=_bio_row(last_bio="first"))
    monkeypatch.setattr(db_client, "get_db", lambda: fake)

    assert (await db_client.get_bio_state(OWNER))["last_bio"] == "first"
    fake.tables["bio_state"][OWNER]["last_bio"] = "second"

    clock["now"] += db_client._BIO_STATE_CACHE_TTL_SECONDS - 1
    assert (await db_client.get_bio_state(OWNER))["last_bio"] == "first"
    assert fake.count("bio_state", "select") == 1

    clock["now"] += 2
    assert (await db_client.get_bio_state(OWNER))["last_bio"] == "second"
    assert fake.count("bio_state", "select") == 2


@pytest.mark.asyncio
async def test_update_invalidates_cache(monkeypatch):
    fake = _FakeDB(bio_row=_bio_row(last_bio="old"))
    monkeypatch.setattr(db_client, "get_db", lambda: fake)

    await db_client.get_bio_state(OWNER)
    await db_client.update_bio_state(OWNER, {"last_bio": "new"})
    refreshed = await db_client.get_bio_state(OWNER)

    assert refreshed["last_bio"] == "new"
    assert fake.count("bio_state", "update") == 1
    assert fake.count("bio_state", "select") == 2


@pytest.mark.asyncio
async def test_failed_write_does_not_leave_stale_cached_value(monkeypatch):
    fake = _FakeDB(bio_row=_bio_row(last_bio="old"))
    monkeypatch.setattr(db_client, "get_db", lambda: fake)

    await db_client.get_bio_state(OWNER)
    fake.update_error = RuntimeError("write failed")
    await db_client.update_bio_state(OWNER, {"last_bio": "fallback-new"})

    assert db_client._fallback["bio_state"][OWNER]["last_bio"] == "fallback-new"
    fake.fail = True
    value = await db_client.get_bio_state(OWNER)

    assert value["last_bio"] == "fallback-new"
    assert fake.count("bio_state", "select") == 2


@pytest.mark.asyncio
async def test_get_or_create_populates_cache_and_invalidates_first(monkeypatch):
    fake = _FakeDB()
    monkeypatch.setattr(db_client, "get_db", lambda: fake)

    created = await db_client.get_or_create_bio_state(OWNER)
    calls_after_create = len(fake.calls)
    again = await db_client.get_or_create_bio_state(OWNER)

    assert created["owner_id"] == OWNER
    assert again["owner_id"] == OWNER
    assert [op for _table, op in fake.calls[:calls_after_create]] == [
        "select", "insert", "select",
    ]
    assert len(fake.calls) == calls_after_create, "the created state is cached"
    assert len(db_client._bio_state_cache) == 1


def test_cache_is_bounded(monkeypatch):
    fake = _FakeDB()
    for owner_id in range(db_client._BIO_STATE_CACHE_MAX_ENTRIES + 5):
        fake.tables["bio_state"][owner_id] = _bio_row(owner_id=owner_id)
    monkeypatch.setattr(db_client, "get_db", lambda: fake)

    for owner_id in range(db_client._BIO_STATE_CACHE_MAX_ENTRIES + 5):
        assert db_client._get_bio_state_sync(owner_id)["owner_id"] == owner_id

    assert len(db_client._bio_state_cache) <= db_client._BIO_STATE_CACHE_MAX_ENTRIES


@pytest.mark.asyncio
async def test_username_state_is_cached_by_its_own_bounded_cache(monkeypatch):
    fake = _FakeDB(username_row={"owner_id": OWNER, "last_name": "name"})
    monkeypatch.setattr(db_client, "get_db", lambda: fake)

    await db_client.get_username_state(OWNER)
    await db_client.get_username_state(OWNER)

    assert fake.count("username_state", "select") == 1


def test_in_flight_read_cannot_overwrite_cache_after_write(monkeypatch):
    fake = _FakeDB(bio_row=_bio_row(last_bio="old"))
    started = threading.Event()
    release = threading.Event()
    first_select = [True]

    def hook(owner):
        snapshot = copy.deepcopy(fake.tables["bio_state"].get(owner))
        if first_select[0]:
            first_select[0] = False
            started.set()
            assert release.wait(timeout=5)
        return snapshot

    fake.select_hook = hook
    monkeypatch.setattr(db_client, "get_db", lambda: fake)

    result = {}

    def reader():
        result["value"] = db_client._get_bio_state_sync(OWNER)

    thread = threading.Thread(target=reader)
    thread.start()
    assert started.wait(timeout=5)

    db_client._update_bio_state_sync(OWNER, {"last_bio": "new"})
    release.set()
    thread.join(timeout=5)
    assert not thread.is_alive()

    assert result["value"]["last_bio"] == "old"
    fake.select_hook = None
    fresh = db_client._get_bio_state_sync(OWNER)
    assert fresh["last_bio"] == "new"
    assert fake.count("bio_state", "select") == 2
