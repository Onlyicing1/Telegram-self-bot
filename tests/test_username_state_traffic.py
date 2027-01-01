"""Focused regression tests for recurring username_state traffic.

The username profile engine now keeps rendered minute values and the last
applied Telegram value in process memory. Durable configuration stays in
Supabase and is read through a bounded, single-flight, process-local cache.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from backend.db import client as db_client  # import before profile package cycle
from backend.helper import symbols as sym
from backend.profile import scheduler as profile_scheduler
from backend.profile.engine import ProfileEngine
from backend.services import bio_guardian, settings_service, username_service
from backend.username import engine as username_engine

OWNER = 7770001


class _Result:
    def __init__(self, data):
        self.data = data


class _Query:
    def __init__(self, db, table):
        self._db = db
        self._table = table
        self._op = None
        self._payload = None
        self._owner = None

    def select(self, *_args):
        self._op = "select"
        return self

    def eq(self, column, value):
        if column == "owner_id":
            self._owner = value
        return self

    def maybe_single(self):
        return self

    def update(self, updates):
        self._op = "update"
        self._payload = dict(updates)
        return self

    def insert(self, row):
        self._op = "insert"
        self._payload = dict(row)
        return self

    def execute(self):
        rows = self._db.rows.setdefault(self._table, {})
        if self._op == "select":
            self._db.selects += 1
            if self._db.fail_reads > 0:
                self._db.fail_reads -= 1
                raise RuntimeError("username_state read failed")
            row = rows.get(self._owner)
            return _Result(dict(row) if row is not None else None)
        if self._op == "update":
            self._db.patches += 1
            row = rows.get(self._owner)
            if row is None:
                row = {"owner_id": self._owner}
                rows[self._owner] = row
            row.update(self._payload)
            return _Result(None)
        if self._op == "insert":
            self._db.inserts += 1
            rows[self._payload["owner_id"]] = dict(self._payload)
            return _Result(None)
        raise AssertionError(f"unexpected query op {self._op}")


class _FakeDB:
    def __init__(self, rows: dict[int, dict] | None = None):
        self.rows = {"username_state": {OWNER: dict(rows)} if rows else {}}
        self.selects = 0
        self.patches = 0
        self.inserts = 0
        self.fail_reads = 0

    def table(self, name):
        return _Query(self, name)


class _FakeClient:
    def __init__(self, failures: list[BaseException | None] | None = None, delay: float = 0.0):
        self._failures = list(failures or [])
        self._delay = delay
        self.requests: list = []

    @property
    def calls(self) -> int:
        return len(self.requests)

    async def __call__(self, request):
        self.requests.append(request)
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._failures:
            failure = self._failures.pop(0)
            if failure is not None:
                raise failure
        return None


class _Clock:
    def __init__(self):
        self.current = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    def set(self, hour: int, minute: int) -> None:
        self.current = self.current.replace(hour=hour, minute=minute, second=0, microsecond=0)

    def advance_minutes(self, minutes: int) -> None:
        self.current = self.current + timedelta(minutes=minutes)


def _install_clock(monkeypatch) -> _Clock:
    import backend.profile.engine as profile_engine

    clock = _Clock()

    class _FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            value = clock.current
            return value.astimezone(tz) if tz is not None else value

    monkeypatch.setattr(profile_engine, "datetime", _FakeDateTime)
    return clock


def _install_db(monkeypatch, db: _FakeDB) -> None:
    async def _instant_run_sync(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(db_client, "get_db", lambda: db)
    monkeypatch.setattr(db_client, "_run_sync", _instant_run_sync)


def _register_username_engine() -> None:
    username_engine._engine._ensure_registered()


@pytest.fixture(autouse=True)
def _isolate_username_state(monkeypatch):
    saved_updaters = list(profile_scheduler._updaters)
    saved_active = set(profile_scheduler._active_engines)
    saved_client = profile_scheduler._client
    saved_registered = username_engine._engine._registered
    saved_username_fallback = dict(db_client._fallback.get("username_state", {}))

    profile_scheduler._updaters = []
    profile_scheduler._active_engines = set()
    profile_scheduler._client = None
    username_engine._engine._registered = False
    username_engine._engine.reset_memory_for_tests()
    db_client.reset_username_state_cache_for_tests()
    db_client._fallback["username_state"] = {}
    bio_guardian.reset_window_for_tests()
    monkeypatch.setattr(settings_service, "dashboard_font", lambda: "default")
    yield
    profile_scheduler._updaters = saved_updaters
    profile_scheduler._active_engines = saved_active
    profile_scheduler._client = saved_client
    username_engine._engine._registered = saved_registered
    username_engine._engine.reset_memory_for_tests()
    db_client.reset_username_state_cache_for_tests()
    db_client._fallback["username_state"] = saved_username_fallback
    bio_guardian.reset_window_for_tests()


def _seed_row(
    *,
    template: str = "{time} | {mood}",
    mood: str = "😊",
    custom_text: str = "",
    is_active: bool = True,
    last_name: str = "",
) -> dict:
    return {
        "owner_id": OWNER,
        "template": template,
        "mood": mood,
        "custom_text": custom_text,
        "is_active": is_active,
        "last_name": last_name,
    }


@pytest.mark.asyncio
async def test_multiple_minute_ticks_use_one_get_zero_patches_and_correct_updates(monkeypatch):
    db = _FakeDB(_seed_row())
    _install_db(monkeypatch, db)
    clock = _install_clock(monkeypatch)
    _register_username_engine()
    client = _FakeClient()
    monkeypatch.setattr(profile_scheduler, "_client", client)

    expected = []
    for minute in range(5):
        clock.set(12, minute)
        expected.append(f"12:0{minute} | 😊")
        await profile_scheduler._run_tick(OWNER, "UTC")

    assert db.selects == 1
    assert db.patches == 0
    assert [getattr(req, "first_name", None) for req in client.requests] == expected


@pytest.mark.asyncio
async def test_rendering_uses_configured_local_timezone(monkeypatch):
    db = _FakeDB(_seed_row(template="{time}"))
    _install_db(monkeypatch, db)
    clock = _install_clock(monkeypatch)
    clock.set(12, 0)
    _register_username_engine()
    client = _FakeClient()
    monkeypatch.setattr(profile_scheduler, "_client", client)

    await profile_scheduler._run_tick(OWNER, "Asia/Tehran")

    local = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc).astimezone(ZoneInfo("Asia/Tehran"))
    assert [getattr(req, "first_name", None) for req in client.requests] == [local.strftime("%H:%M")]


@pytest.mark.asyncio
async def test_configuration_and_activation_changes_apply_without_ttl(monkeypatch):
    db = _FakeDB(_seed_row(template="{text}", custom_text="A", last_name="A"))
    _install_db(monkeypatch, db)
    clock = _install_clock(monkeypatch)
    _register_username_engine()
    client = _FakeClient()
    monkeypatch.setattr(profile_scheduler, "_client", client)
    monkeypatch.setattr(username_service.username_engine, "start_cron", MagicMock())
    monkeypatch.setattr(username_service.username_engine, "stop_cron", AsyncMock())

    await profile_scheduler._run_tick(OWNER, "UTC")
    assert client.calls == 0  # persisted last_name matches initial render

    await username_service.do_text(OWNER, "B")
    await profile_scheduler._run_tick(OWNER, "UTC")
    assert getattr(client.requests[-1], "first_name", None) == "B"

    await username_service.do_template(OWNER, "{mood}")
    await profile_scheduler._run_tick(OWNER, "UTC")
    assert getattr(client.requests[-1], "first_name", None) == "😊"

    await username_service.do_mood(OWNER, "🔥")
    await profile_scheduler._run_tick(OWNER, "UTC")
    assert getattr(client.requests[-1], "first_name", None) == "🔥"

    # Turning off becomes effective on the very next tick (cache invalidated).
    await username_service.do_off(OWNER)
    calls_before_off = client.calls
    await profile_scheduler._run_tick(OWNER, "UTC")
    assert client.calls == calls_before_off

    # Change mood while inactive, then re-activate: next tick applies it.
    await username_service.do_mood(OWNER, "💤")
    await profile_scheduler._run_tick(OWNER, "UTC")
    assert client.calls == calls_before_off
    await username_service.do_on(MagicMock(), OWNER, "UTC")
    await profile_scheduler._run_tick(OWNER, "UTC")
    assert getattr(client.requests[-1], "first_name", None) == "💤"
    assert db.patches == 6  # only explicit settings writes: text/template/mood/off/mood/on


@pytest.mark.asyncio
async def test_external_change_becomes_visible_after_ttl(monkeypatch):
    db = _FakeDB(_seed_row(template="A", last_name="A"))
    _install_db(monkeypatch, db)
    clock = _install_clock(monkeypatch)
    cache_now = [1000.0]
    monkeypatch.setattr(db_client, "_username_state_cache_now", lambda: cache_now[0])
    _register_username_engine()
    client = _FakeClient()
    monkeypatch.setattr(profile_scheduler, "_client", client)

    await profile_scheduler._run_tick(OWNER, "UTC")
    assert db.selects == 1
    assert client.calls == 0

    # Out-of-process change: mutate storage directly, bypassing invalidation.
    db.rows["username_state"][OWNER]["template"] = "B"
    cache_now[0] = 1000.0 + db_client._USERNAME_STATE_CACHE_TTL_S - 1
    await profile_scheduler._run_tick(OWNER, "UTC")
    assert db.selects == 1
    assert client.calls == 0

    cache_now[0] = 1000.0 + db_client._USERNAME_STATE_CACHE_TTL_S + 1
    await profile_scheduler._run_tick(OWNER, "UTC")
    assert db.selects == 2
    assert [getattr(req, "first_name", None) for req in client.requests] == ["B"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("rejected"), asyncio.TimeoutError()])
async def test_failed_telegram_update_is_retried(monkeypatch, failure):
    db = _FakeDB(_seed_row(template="Static", last_name=""))
    _install_db(monkeypatch, db)
    _install_clock(monkeypatch)
    _register_username_engine()
    client = _FakeClient(failures=[failure])
    monkeypatch.setattr(profile_scheduler, "_client", client)

    await profile_scheduler._run_tick(OWNER, "UTC")
    assert client.calls == 1
    assert username_engine.last_applied(OWNER) == ""

    await profile_scheduler._run_tick(OWNER, "UTC")
    assert client.calls == 2
    assert username_engine.last_applied(OWNER) == "Static"

    await profile_scheduler._run_tick(OWNER, "UTC")
    assert client.calls == 2  # applied value is now deduplicated
    assert db.patches == 0
    assert db.rows["username_state"][OWNER]["last_name"] == ""


@pytest.mark.asyncio
async def test_show_reports_in_memory_last_applied_value(monkeypatch):
    db = _FakeDB(_seed_row(template="{time}", last_name="old-baseline"))
    _install_db(monkeypatch, db)
    clock = _install_clock(monkeypatch)
    clock.set(12, 0)
    _register_username_engine()
    client = _FakeClient()
    monkeypatch.setattr(profile_scheduler, "_client", client)

    await profile_scheduler._run_tick(OWNER, "UTC")
    assert username_engine.last_applied(OWNER) == "12:00"

    shown = await username_service.do_show(OWNER, "UTC")
    assert "Last Name: 12:00" in shown
    assert "old-baseline" not in shown
    assert "Status: `OFF`" in shown
    assert db.patches == 0


@pytest.mark.asyncio
async def test_restart_uses_persisted_last_name_as_baseline(monkeypatch):
    db = _FakeDB(_seed_row(template="{time}", last_name="12:05"))
    _install_db(monkeypatch, db)
    clock = _install_clock(monkeypatch)
    clock.set(12, 5)
    _register_username_engine()
    client = _FakeClient()
    monkeypatch.setattr(profile_scheduler, "_client", client)

    await profile_scheduler._run_tick(OWNER, "UTC")
    assert client.calls == 0  # baseline equals current local render
    assert db.selects == 1

    clock.advance_minutes(1)
    await profile_scheduler._run_tick(OWNER, "UTC")
    assert [getattr(req, "first_name", None) for req in client.requests] == ["12:06"]
    assert db.patches == 0

    # Simulate a process restart: memory and cache are gone, persisted
    # baseline stays in Supabase.
    username_engine._engine.reset_memory_for_tests()
    db_client.reset_username_state_cache_for_tests()
    clock.advance_minutes(1)
    await profile_scheduler._run_tick(OWNER, "UTC")
    assert [getattr(req, "first_name", None) for req in client.requests] == ["12:06", "12:07"]
    assert db.selects == 2
    assert db.patches == 0

    shown = await username_service.do_show(OWNER, "UTC")
    assert "Last Name: 12:07" in shown


@pytest.mark.asyncio
async def test_failed_read_is_not_cached(monkeypatch):
    db = _FakeDB(_seed_row())
    db.fail_reads = 1
    _install_db(monkeypatch, db)

    assert await db_client.get_username_state(OWNER) is None
    assert OWNER not in db_client._username_state_cache
    assert db.selects == 1

    state = await db_client.get_username_state(OWNER)
    assert state is not None
    assert state["is_active"] is True
    assert db.selects == 2


@pytest.mark.asyncio
async def test_concurrent_cache_misses_share_one_read(monkeypatch):
    db = _FakeDB(_seed_row())
    calls = {"n": 0}

    async def _slow_run_sync(fn, *args, **kwargs):
        calls["n"] += 1
        await asyncio.sleep(0.01)
        return fn(*args, **kwargs)

    monkeypatch.setattr(db_client, "get_db", lambda: db)
    monkeypatch.setattr(db_client, "_run_sync", _slow_run_sync)
    db_client.reset_username_state_cache_for_tests()

    first, second = await asyncio.gather(
        db_client.get_username_state(OWNER),
        db_client.get_username_state(OWNER),
    )

    assert first == second
    assert db.selects == 1
    assert calls["n"] == 1


@pytest.mark.asyncio
async def test_concurrent_update_attempts_do_not_duplicate(monkeypatch):
    db = _FakeDB(_seed_row(template="Static", last_name=""))
    _install_db(monkeypatch, db)
    _install_clock(monkeypatch)
    _register_username_engine()
    client = _FakeClient(delay=0.01)
    monkeypatch.setattr(profile_scheduler, "_client", client)

    await asyncio.gather(
        profile_scheduler._run_tick(OWNER, "UTC"),
        profile_scheduler._run_tick(OWNER, "UTC"),
    )

    assert client.calls == 1
    assert username_engine.last_applied(OWNER) == "Static"
    assert db.patches == 0


@pytest.mark.asyncio
async def test_combined_bio_and_username_update_stays_one_request_and_bio_persists(monkeypatch):
    db = _FakeDB(_seed_row(template="{text}", custom_text="U", last_name=""))
    _install_db(monkeypatch, db)
    _install_clock(monkeypatch)
    client = _FakeClient()
    monkeypatch.setattr(profile_scheduler, "_client", client)

    bio_state = {
        "is_active": True,
        "template": "BIO {mood}",
        "mood": "X",
        "custom_text": "",
        "last_bio": "",
    }
    bio_writes = []

    async def bio_get(owner_id):
        return bio_state

    async def bio_update(owner_id, updates):
        bio_writes.append(updates)
        bio_state.update(updates)

    bio = ProfileEngine(
        name="bio",
        field="about",
        state_key="last_bio",
        default_template="{mood}",
        get_state=bio_get,
        update_state=bio_update,
    )
    bio._ensure_registered()
    _register_username_engine()

    await profile_scheduler._run_tick(OWNER, "UTC")

    assert client.calls == 1
    request = client.requests[0]
    assert getattr(request, "about", None) == "BIO X"
    assert getattr(request, "first_name", None) == "U"
    assert len(bio_writes) == 1
    assert bio_writes[0]["last_bio"] == "BIO X"
    assert db.patches == 0

    await profile_scheduler._run_tick(OWNER, "UTC")
    assert client.calls == 1
    assert len(bio_writes) == 1
