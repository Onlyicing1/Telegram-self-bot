"""Regression tests for task editing, Automatic Fallback persistence, and the
shared model catalog cache.

1. A scheduler/runtime version bump (next_run_at advance) must not make an open
   task edit fail stale; a genuine concurrent definition change still does, and
   Reload adopts the current version.
2. Automatic Fallback ON persists through save, reopen, and later updates, and
   the durable repository writes only the canonical toggle-only route.
3. The model selector reads the shared Model Testing / discovery in-memory
   cache (no duplicate cache) and opening Test Modules uses the in-memory
   payload without polling the database when that cache is populated.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from backend.ai import model_discovery
from backend.ai.database.task_repository import (
    InMemoryTaskRepository,
    SupabaseTaskRepository,
)
from backend.bot.handlers import ai as ai_module
from backend.bot.handlers import taskloom as handler
from backend.helper import inline_engine

OWNER = 7711
CHAT = -1007
BASE = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
OPENAI = "openai"
PRIMARY = "gpt-4o-mini"


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture()
def wizard_env(monkeypatch):
    import backend.ai.database.manager as manager

    repo = InMemoryTaskRepository()

    class _Manager:
        task = repo

    monkeypatch.setattr(manager, "get_repository_manager", lambda: _Manager())
    inline_engine.set_owner_id(OWNER)
    handler._drafts.clear()
    handler.reset_model_catalog_cache()
    handler.register(client=None, owner_id=OWNER, tz_str="UTC")
    yield handler, repo
    handler._drafts.clear()
    handler.reset_model_catalog_cache()


def _buttons(buttons) -> list[tuple[str, str]]:
    rows = []
    for row in buttons or []:
        for button in (row if isinstance(row, list) else [row]):
            if isinstance(button, (tuple, list)) and len(button) == 2:
                label, raw = button
                data = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                rows.append((str(label), data))
                continue
            raw = getattr(button, "data", button)
            data = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            rows.append((str(getattr(button, "text", "")), data))
    return rows


def _provider_index(provider: str) -> int:
    return next(
        index
        for index, item in enumerate(handler.task_wizard.task_model_routing.chat_provider_choices())
        if item["name"] == provider
    )


def _create_ai_task_with_fallback(wizard, repo) -> object:
    _run(wizard._wizard_action(None, "set:action:bio", CHAT))
    _run(wizard._wizard_action(None, "set:mode:ai", CHAT))
    _run(wizard._wizard_action(None, "set:model_mode:manual", CHAT))
    _run(wizard._wizard_action(None, f"set:model_provider:{_provider_index(OPENAI)}", CHAT))
    models = wizard._model_choices(OPENAI)
    assert PRIMARY in models
    _run(wizard._wizard_action(None, f"set:model_name:{models.index(PRIMARY)}", CHAT))
    _run(wizard._wizard_action(None, "set:model_fallback:1", CHAT))
    _run(wizard._wizard_action(None, "step:schedule", CHAT))
    _run(wizard._wizard_input_handler("interval")("10", CHAT, 1, 0, 0))
    _run(wizard._wizard_action(None, "step:review", CHAT))
    _run(wizard._wizard_action(None, "create", CHAT))
    tasks = _run(repo.list_tasks(OWNER))
    assert len(tasks) == 1
    return tasks[0]


def test_runtime_version_advance_does_not_make_an_open_edit_stale(wizard_env):
    wizard, repo = wizard_env
    task = _create_ai_task_with_fallback(wizard, repo)
    assert task.model_routing == {
        "mode": "manual", "provider": OPENAI, "model": PRIMARY, "fallback": True,
    }

    _run(wizard._wizard_panel(None, f"edit:{task.id}"))
    _run(wizard._wizard_input_handler("interval")("3", CHAT, 1, 0, 0))

    # Scheduler/runtime bookkeeping advances the CAS token while the form is open.
    advanced = _run(
        repo.advance_next_run(
            OWNER, task.id, task.version, task.next_run_at + timedelta(seconds=600)
        )
    )
    assert advanced.version == task.version + 1

    _title, body, _buttons_ = _run(wizard._wizard_action(None, "create", CHAT))
    current = _run(repo.get_task(OWNER, task.id))

    assert "stale version" not in body
    assert "Task #" in body and "updated" in body
    assert current.schedule == {"seconds": 180}
    assert current.version == advanced.version + 1


def test_genuine_concurrent_definition_change_still_fails_stale_and_reload_recovers(wizard_env):
    wizard, repo = wizard_env
    task = _create_ai_task_with_fallback(wizard, repo)
    _run(wizard._wizard_panel(None, f"edit:{task.id}"))
    _run(wizard._wizard_input_handler("interval")("4", CHAT, 1, 0, 0))

    # A real concurrent definition edit (label) must never be overwritten.
    changed = _run(
        repo.update_task(OWNER, task.id, task.version, {"label": "changed elsewhere"})
    )

    _title, body, buttons = _run(wizard._wizard_action(None, "create", CHAT))
    assert "stale version" in body and "nothing was saved" in body
    current = _run(repo.get_task(OWNER, task.id))
    assert current.label == "changed elsewhere"
    assert current.schedule == {"seconds": 600}
    assert f"action:taskloom_wizard:step:{wizard.STEP_EDIT}" in [
        data for _label, data in _buttons(buttons)
    ]

    _title, body, _buttons_ = _run(wizard._wizard_action(None, "reload", CHAT))
    draft = wizard._draft(OWNER)
    assert draft.editing_version == changed.version
    assert draft.step == wizard.STEP_EDIT
    assert "stale version" not in body


def test_fallback_on_survives_reopen_and_subsequent_definition_updates(wizard_env):
    wizard, repo = wizard_env
    task = _create_ai_task_with_fallback(wizard, repo)

    # Reopen: the editor shows the stored toggle ON.
    _run(wizard._wizard_panel(None, f"edit:{task.id}"))
    draft = wizard._draft(OWNER)
    assert draft.fallback_enabled is True
    _title, body, _buttons_ = _run(wizard._wizard_action(None, "step:model", CHAT))
    assert "**Automatic Fallback:** On" in body

    # Save a non-model edit: the toggle must remain ON.
    _run(wizard._wizard_input_handler("interval")("12", CHAT, 1, 0, 0))
    _run(wizard._wizard_action(None, "step:review", CHAT))
    _run(wizard._wizard_action(None, "create", CHAT))
    saved = _run(repo.get_task(OWNER, task.id))
    assert saved.model_routing["fallback"] is True

    # Reopen again after the update.
    _run(wizard._wizard_panel(None, f"edit:{saved.id}"))
    assert wizard._draft(OWNER).fallback_enabled is True


class _FakeUpdateQuery:
    def __init__(self, client, table_name):
        self.client, self.table_name = client, table_name
        self.filters: list[tuple[str, object]] = []
        self.payload: dict = {}
        self.operation = ""

    def select(self, *_args, **_kwargs):
        self.operation = "select"
        return self

    def update(self, payload):
        self.operation = "update"
        self.payload = payload
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def maybe_single(self):
        self.single = True
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    def execute(self):
        rows = self.client.rows[self.table_name]
        matches = [
            row for row in rows
            if all(row.get(key) == value for key, value in self.filters)
        ]
        if self.operation == "update":
            for row in matches:
                row.update(self.payload)
        data = matches[0] if matches else None
        return SimpleNamespace(data=data)


class _FakeClient:
    def __init__(self, rows):
        self.rows = {"ai_tasks": [dict(row) for row in rows]}

    def table(self, name):
        return _FakeUpdateQuery(self, name)


def _task_row(**overrides):
    row = {
        "id": 7,
        "owner_id": OWNER,
        "label": "Update Bio",
        "status": "active",
        "version": 1,
        "schedule_type": "interval",
        "schedule": {"seconds": 600},
        "timezone": "UTC",
        "next_run_at": None,
        "actions": [{"name": "bio_set_text", "arguments": {"text": ""}}],
        "notification_destination": {},
        "ai_instruction": "update my bio, with a randomly generated dialogue",
        "model_routing": {},
        "created_at": "2026-12-17T12:00:00+00:00",
        "updated_at": "2026-12-17T12:00:00+00:00",
        "terminal_at": None,
    }
    row.update(overrides)
    return row


def test_supabase_update_persists_canonical_fallback_toggle_and_strips_legacy_lists():
    client = _FakeClient([_task_row()])
    repo = SupabaseTaskRepository(client, InMemoryTaskRepository())
    legacy = {
        "mode": "manual",
        "provider": OPENAI,
        "model": PRIMARY,
        "fallback": True,
        "fallback_scope": "cross_provider",
        "fallbacks": [{"provider": "gemini", "model": "gemini-2.5-flash"}],
    }
    updated = _run(repo.update_task(OWNER, 7, 1, {"model_routing": legacy}))
    canonical = {
        "mode": "manual", "provider": OPENAI, "model": PRIMARY, "fallback": True,
    }
    assert updated.model_routing == canonical
    stored = client.rows["ai_tasks"][0]["model_routing"]
    assert stored == canonical
    assert "fallbacks" not in stored and "fallback_scope" not in stored

    reloaded = _run(repo.get_task(OWNER, 7))
    assert reloaded.model_routing == canonical


def test_taskloom_model_choices_read_the_shared_discovery_cache_without_duplication():
    model_discovery.clear_cache()
    try:
        def _publish(ids):
            model_discovery._model_cache[OPENAI] = {
                "models": [
                    model_discovery.ModelInfo(id=model_id, name=model_id, provider=OPENAI)
                    for model_id in ids
                ],
                "timestamp": time.time(),
                "fingerprint": "test",
                "status": "ok",
            }
            model_discovery._last_status[OPENAI] = "ok"
            model_discovery._last_source[OPENAI] = "api"

        _publish(["gpt-new"])
        assert handler._model_choices(OPENAI) == ["gpt-new"]
        assert handler._model_catalog_status(OPENAI)["status"] == "ok"

        # The normal shared cache refresh changes what the selector sees
        # immediately; there is no second selector cache holding the old list.
        _publish(["gpt-new", "gpt-newer"])
        assert handler._model_choices(OPENAI) == ["gpt-new", "gpt-newer"]
    finally:
        model_discovery.clear_cache()


def _test_payload(model: str) -> dict:
    return {
        "success": True,
        "results": [
            {
                "provider": OPENAI,
                "display_name": "OpenAI",
                "model": model,
                "status": "AVAILABLE",
                "latency_s": 0.1,
            }
        ],
        "summary": {"available": 1},
    }


def test_test_modules_reopen_uses_in_memory_payload_and_sees_refreshed_models():
    original = ai_module._last_test_payload
    ai_module._last_test_payload = _test_payload("gpt-cached")
    try:
        with patch.object(
            ai_module,
            "_runtime_pair",
            return_value=(OPENAI, PRIMARY),
        ), patch(
            "backend.ai.test_snapshot.load_snapshot",
            AsyncMock(side_effect=AssertionError("must not poll the DB when cached")),
        ):
            _title, body, buttons = _run(
                ai_module._ai_test_models_action(MagicMock(), "", 0)
            )
        assert any("gpt-cached" in label for label, _data in _buttons(buttons))

        # A completed refresh replaces the in-memory cache; reopening shows the
        # newly eligible model without reading the database.
        ai_module._last_test_payload = _test_payload("gpt-newly-eligible")
        with patch.object(
            ai_module,
            "_runtime_pair",
            return_value=(OPENAI, PRIMARY),
        ), patch(
            "backend.ai.test_snapshot.load_snapshot",
            AsyncMock(side_effect=AssertionError("must not poll the DB when cached")),
        ):
            _title, body, buttons = _run(
                ai_module._ai_test_models_action(MagicMock(), "", 0)
            )
        assert any("gpt-newly-eligible" in label for label, _data in _buttons(buttons))
    finally:
        ai_module._last_test_payload = original
