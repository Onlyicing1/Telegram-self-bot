"""Suppressed store work must not repeat while the provider refuses requests.

Production shape (2026-12-03, three-minute Render log sample): 78 ``[AED_DB]``
lines, every one of them reporting that its request was SUPPRESSED by the
egress-quota breaker. Those lines are not outbound requests — ``run_sync_db``
raises ``SupabaseRestricted`` before any worker or socket — but they are real
work, and they repeated because two loops never learned that the failure was
permanent for the duration of the restriction:

* ``db.client.aed_store_mode`` cached its decision only for a DEFINITIVE probe
  result, so a restriction refusal re-probed on every AED entry point;
* ``anti_edit_delete_service.ensure_loaded_async`` retried the configuration
  read every ``_LOAD_RETRY_SECONDS`` (5 s) forever, from three capture handlers
  that each call it on every incoming update.

36 five-second ticks x the store probe plus the configuration read is the
observed 72 lines (plus a few from the panel/retention paths), i.e. exactly the
production rate. ``private_message_service`` carried the same 5-second retry.

These tests drive the real store helpers, the real breaker and the real service
load paths. Nothing waits and nothing touches Supabase.
"""
from __future__ import annotations

import logging

import pytest

from backend.db import client as db_client
from backend.db import restriction
from backend.db.restriction import SupabaseRestricted
from backend.services import anti_edit_delete_service as aed
from backend.services import private_message_service as pm

_RESTRICTED_AT = "2026-12-03T00:00:00+00:00"


@pytest.fixture(autouse=True)
def _clean():
    restriction.reset_for_tests()
    db_client.reset_aed_store_mode()
    aed.reset_in_memory()
    aed.configure_owner(4242)
    pm.reset_in_memory()
    yield
    restriction.reset_for_tests()
    db_client.reset_aed_store_mode()
    aed.reset_in_memory()
    pm.reset_in_memory()


def _confirm_restriction() -> None:
    """Open the breaker exactly the way production does: an explicit refusal."""
    restriction.note_restriction()
    assert restriction.is_restricted() is True


def _aed_logs(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "[AED_DB]" in r.getMessage()]


# ── the shared predicate ─────────────────────────────────────────────────────


def test_store_reads_blocked_follows_the_breaker():
    assert db_client.store_reads_blocked() is False
    _confirm_restriction()
    assert db_client.store_reads_blocked() is True
    restriction.reset_for_tests()
    assert db_client.store_reads_blocked() is False


# ── the store probe ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_aed_store_mode_does_not_dispatch_a_probe_while_restricted(monkeypatch, caplog):
    """A restriction must not spend a worker dispatch or a log line per call."""
    _confirm_restriction()
    dispatches: list[tuple] = []

    async def _dispatch(*args, **kwargs):
        dispatches.append(args)
        raise SupabaseRestricted()

    monkeypatch.setattr(db_client, "run_sync_db", _dispatch)
    db_client.reset_aed_store_mode()

    with caplog.at_level(logging.DEBUG):
        assert await db_client.aed_store_mode() == "legacy"
        assert await db_client.aed_store_mode() == "legacy"
        assert await db_client.aed_store_mode() == "legacy"

    assert dispatches == []
    assert _aed_logs(caplog) == []


@pytest.mark.asyncio
async def test_aed_store_mode_uses_a_cached_decision_without_probing(monkeypatch):
    """A decision already established by a definitive probe still wins."""
    dispatches: list[tuple] = []

    async def _dispatch(*args, **kwargs):
        dispatches.append(args)
        return "dedicated", True

    monkeypatch.setattr(db_client, "run_sync_db", _dispatch)
    db_client.reset_aed_store_mode()
    assert await db_client.aed_store_mode() == "dedicated"
    assert len(dispatches) == 1

    _confirm_restriction()
    assert await db_client.aed_store_mode() == "dedicated"
    assert len(dispatches) == 1, "a cached decision must never re-probe"


@pytest.mark.asyncio
async def test_aed_store_mode_probes_again_once_the_restriction_clears(monkeypatch):
    """The short-circuit is never cached, so recovery re-decides for real."""
    dispatches: list[tuple] = []

    async def _dispatch(*args, **kwargs):
        dispatches.append(args)
        return "dedicated", True

    monkeypatch.setattr(db_client, "run_sync_db", _dispatch)
    db_client.reset_aed_store_mode()
    _confirm_restriction()
    assert await db_client.aed_store_mode() == "legacy"
    assert dispatches == []

    restriction.reset_for_tests()
    assert await db_client.aed_store_mode() == "dedicated"
    assert len(dispatches) == 1
    assert await db_client.aed_store_mode() == "dedicated"
    assert len(dispatches) == 1


# ── the anti-edit / anti-delete configuration load ───────────────────────────


@pytest.mark.asyncio
async def test_aed_config_load_is_skipped_entirely_while_restricted(monkeypatch, caplog):
    """The production 3-minute window, driven through the REAL load path.

    Before the fix this emitted one probe line plus one read line per 5-second
    tick (the observed 78 lines). A restriction must emit none, and the feature
    must stay exactly as disabled as an unreadable store makes it.
    """
    _confirm_restriction()

    async def _dispatch(*args, **kwargs):
        raise SupabaseRestricted()

    monkeypatch.setattr(db_client, "run_sync_db", _dispatch)

    with caplog.at_level(logging.DEBUG):
        for _ in range(36):
            aed._load_retry_at = 0.0       # each 5-second retry window elapses
            await aed.ensure_loaded_async()

    assert _aed_logs(caplog) == []
    assert aed.is_enabled() is False
    assert aed.state() == aed.default_state()


@pytest.mark.asyncio
async def test_aed_config_loads_on_the_first_event_after_recovery(monkeypatch):
    """The skip must never pin the feature: recovery loads normally."""
    reads: list[int] = []

    async def _read(owner):
        reads.append(owner)
        return {"enabled": True, "categories": list(aed.CATEGORIES), "retention_days": 12}

    monkeypatch.setattr(aed, "_read_config", _read)
    _confirm_restriction()
    await aed.ensure_loaded_async()
    assert reads == []
    assert aed.is_enabled() is False

    restriction.reset_for_tests()
    await aed.ensure_loaded_async()
    assert reads == [4242]
    assert aed.is_enabled() is True
    assert aed.retention_days() == 12


@pytest.mark.asyncio
async def test_aed_transient_read_failure_keeps_the_bounded_retry(monkeypatch):
    """A non-restriction failure keeps its existing 5-second retry contract."""
    attempts: list[int] = []

    async def _read(owner):
        attempts.append(owner)
        return None

    monkeypatch.setattr(aed, "_read_config", _read)
    await aed.ensure_loaded_async()
    assert len(attempts) == 1
    assert aed.is_enabled() is False

    await aed.ensure_loaded_async()
    assert len(attempts) == 1, "the retry window must still suppress a second read"

    aed._load_retry_at = 0.0
    await aed.ensure_loaded_async()
    assert len(attempts) == 2, "the read is retried once the window elapses"


# ── the private-message configuration load ───────────────────────────────────


@pytest.mark.asyncio
async def test_private_message_config_load_is_skipped_while_restricted(monkeypatch):
    loads: list[int] = []

    async def _load():
        loads.append(1)

    monkeypatch.setattr(pm, "_load_task_body", _load)
    _confirm_restriction()
    for _ in range(5):
        pm._load_retry_at = 0.0
        await pm.ensure_loaded_async()
    assert loads == []


@pytest.mark.asyncio
async def test_private_message_config_loads_after_recovery(monkeypatch):
    loads: list[int] = []

    async def _load():
        loads.append(1)

    monkeypatch.setattr(pm, "_load_task_body", _load)
    _confirm_restriction()
    await pm.ensure_loaded_async()
    assert loads == []

    restriction.reset_for_tests()
    await pm.ensure_loaded_async()
    assert loads == [1]
