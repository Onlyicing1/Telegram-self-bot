"""A stopped profile engine must not read its state every minute.

The shared scheduler calls every REGISTERED updater. Registration used to
outlive ``stop_cron``, so a stopped engine (Bio while Username kept the loop
alive, or the reverse) still performed its state read on every tick — one
PostgREST request per minute with no consumer.

The lifecycle now unregisters on stop and registers again on start. This test
pins that contract and that another, still-active engine keeps working.
"""
from __future__ import annotations

import asyncio

import pytest

# Import the DB client before the profile package: the profile scheduler reaches
# backend.diagnostics -> backend.helper -> db.client, an existing cycle that
# only resolves cleanly when db.client is already loaded.
from backend.db import client as db_client  # noqa: F401
from backend.profile import scheduler as profile_scheduler
from backend.profile.engine import ProfileEngine


def _engine(name: str, reads: list[int]) -> ProfileEngine:
    async def get_state(owner_id):
        reads.append(owner_id)
        return {"is_active": False}

    async def update_state(owner_id, values):
        return None

    return ProfileEngine(
        name=name,
        field="about" if name == "bio" else "first_name",
        state_key="last_bio" if name == "bio" else "last_name",
        default_template="{time}",
        get_state=get_state,
        update_state=update_state,
    )


@pytest.mark.asyncio
async def test_a_stopped_engine_is_unregistered_and_reads_no_state():
    bio_reads: list[int] = []
    username_reads: list[int] = []
    bio = _engine("bio", bio_reads)
    username = _engine("username", username_reads)

    saved_updaters = list(profile_scheduler._updaters)
    saved_active = set(profile_scheduler._active_engines)
    profile_scheduler._updaters = []
    profile_scheduler._active_engines = set()
    await profile_scheduler.stop_cron()
    try:
        bio.start_cron(object(), 1, "UTC")
        username.start_cron(object(), 1, "UTC")
        await asyncio.sleep(0)  # let both cron tasks enter their first sleep
        assert profile_scheduler.is_running() is True

        await bio.stop_cron()

        assert [name for name, _ in profile_scheduler._updaters] == ["username"]
        bio_reads.clear()
        assert await profile_scheduler._collect_updates(1, "UTC") == {}
        assert bio_reads == [], "a stopped engine still read its state"
        assert username_reads == [1], "the active engine stopped being collected"

        # Restart is the same lifecycle: the updater comes back.
        bio.start_cron(object(), 1, "UTC")
        assert sorted(name for name, _ in profile_scheduler._updaters) == ["bio", "username"]
        await profile_scheduler._collect_updates(1, "UTC")
        assert bio_reads == [1]
    finally:
        await profile_scheduler.stop_cron()
        profile_scheduler._updaters = saved_updaters
        profile_scheduler._active_engines = saved_active
