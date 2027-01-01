"""
Username Engine — renders the Telegram first_name using a template.

This is a thin wrapper over the shared ``ProfileEngine``
(``backend.profile.engine``). Username controls ONLY the "first_name" field and
its own ``username_state`` table. It shares the single per-minute Profile
Scheduler with the Bio engine.

Public interface preserved for callers:
- ``render_username(template, mood, text, tz_str)``
- ``start_cron(client, owner_id, tz_str)``
- ``update_client(client)``
- ``stop_cron()`` (async)
- ``is_running()``
"""

from __future__ import annotations

import asyncio
from typing import Any

from backend.db import client as db_client
from backend.helper import symbols as sym
from backend.profile.engine import ProfileEngine


class UsernameProfileEngine(ProfileEngine):
    """Username profile engine with process-local last-applied state.

    The minute value is rendered locally and the applied value stays in
    process memory. It advances only after the shared scheduler confirms that
    Telegram accepted the ``UpdateProfileRequest``.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._last_applied: dict[int, str] = {}
        self._pending: dict[int, str] = {}
        self._update_locks: dict[int, asyncio.Lock] = {}

    def _update_lock(self, owner_id: int) -> asyncio.Lock:
        lock = self._update_locks.get(owner_id)
        if lock is None:
            lock = asyncio.Lock()
            self._update_locks[owner_id] = lock
        return lock

    async def updater(self, owner_id: int, tz_str: str) -> dict[str, str] | None:
        async with self._update_lock(owner_id):
            state = await self._get_state(owner_id)
            if not state or not state.get("is_active"):
                return None

            if owner_id not in self._last_applied:
                self._last_applied[owner_id] = state.get(self.state_key) or ""
            if owner_id in self._pending:
                return None

            template = state.get("template", self.default_template)
            mood = state.get("mood", sym.ICON_MOOD)
            text = state.get("custom_text", "")

            new_value = self.render(template, mood, text, tz_str)
            if new_value == self._last_applied[owner_id]:
                return None

            self._pending[owner_id] = new_value
            return {self.field: new_value}

    def on_profile_update_success(self, owner_id: int, updates: dict[str, str]) -> None:
        if self.field not in updates:
            return
        self._last_applied[owner_id] = updates[self.field]
        self._pending.pop(owner_id, None)

    def on_profile_update_failure(self, owner_id: int, updates: dict[str, str]) -> None:
        if self.field not in updates:
            return
        self._pending.pop(owner_id, None)

    def last_applied(self, owner_id: int) -> str | None:
        return self._last_applied.get(owner_id)

    def start_cron(self, client, owner_id: int, tz_str: str) -> None:
        self._pending.pop(owner_id, None)
        super().start_cron(client, owner_id, tz_str)

    async def stop_cron(self) -> None:
        self._pending.clear()
        await super().stop_cron()

    def reset_memory_for_tests(self) -> None:
        self._last_applied.clear()
        self._pending.clear()
        self._update_locks.clear()


_engine = UsernameProfileEngine(
    name="username",
    field="first_name",
    state_key="last_name",
    default_template=sym.USERNAME_DEFAULT_TEMPLATE,
    get_state=db_client.get_username_state,
    update_state=db_client.update_username_state,
)

render_username = _engine.render
_get_tz = _engine.get_tz
_username_updater = _engine.updater
last_applied = _engine.last_applied
_reset_memory_for_tests = _engine.reset_memory_for_tests
start_cron = _engine.start_cron
update_client = _engine.update_client
stop_cron = _engine.stop_cron
is_running = _engine.is_running
