"""Per-task routing reliability: stored routes, taxonomy and durable evidence.

These tests pin the boundaries the routing contract depends on:

  * Reading a STORED manual route never consults the transient model catalog.
  * A live-only model survives a restart and a degraded/empty catalog, and
    ``list_due_tasks`` still returns the task with its routing intact.
  * Every routing failure condition has its own reason, and a disabled
    fallback (or an ignored legacy fallback list) is never reported as
    ``fallback_exhausted``.
  * A failed execution persists the provider matrix and the precise reason.
  * Repository row-mapping errors are data failures, never transport
    failures, and never replace a successful query with an in-memory answer.
  * Occurrence action snapshots stay immutable.

The manager/routing tests use the real ``ProviderManager``. Catalog tests
replace the discovery source with a genuinely empty one, not with a fake
routing decision.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from backend.ai import task_model_routing as routing
from backend.ai.database.task_repository import (
    InMemoryTaskRepository,
    SupabaseTaskRepository,
    TaskRepositoryMappingError,
    _task_from_row,
)
from backend.ai.providers.base.capabilities import ProviderCapabilities
from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.base.contract import BaseProvider, ProviderResponse
from backend.ai.providers.manager.manager import ProviderManager
from backend.ai.task_execution import (
    AIActionPreparator,
    TaskExecutionCoordinator,
    TaskPreparationError,
)
from backend.ai.tools.context import ToolContext

OWNER = 9101
LIVE_MODEL = "gemini-3-flash-preview"
TEMPLATES = [{"name": "send_message", "arguments": {"text": ""}}]
INSTRUCTION = "Write a short friendly greeting."


# ── empty catalog (the real discovery source returns nothing) ──────────────


@pytest.fixture
def empty_catalog(monkeypatch):
    """A genuinely empty catalog: no cache and no curated fallback.

    This is the degraded state after a restart, not a monkeypatched routing
    decision: the production ``catalog_snapshot`` still runs.
    """
    from backend.ai import model_discovery

    model_discovery.clear_cache()
    monkeypatch.setattr(model_discovery, "get_cached_models", lambda _p: [])
    monkeypatch.setattr(model_discovery, "fallback_models", lambda _p: [])
    return model_discovery


# ── durable row doubles ────────────────────────────────────────────────────


class _FakeQuery:
    def __init__(self, client, table):
        self.client = client
        self.table_name = table
        self.filters: list[tuple[str, Any]] = []
        self.single = False
        self._limit: int | None = None

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, key, value):
        self.filters.append((key, ("eq", value)))
        return self

    def lte(self, key, value):
        self.filters.append((key, ("lte", value)))
        return self

    def in_(self, key, values):
        self.filters.append((key, ("in", set(values))))
        return self

    def order(self, *_args, **_kwargs):
        return self

    def limit(self, value):
        self._limit = value
        return self

    def maybe_single(self):
        self.single = True
        return self

    def execute(self):
        rows = list(self.client.rows.get(self.table_name, []))
        for key, (kind, value) in self.filters:
            if kind == "eq":
                rows = [row for row in rows if row.get(key) == value]
            elif kind == "lte":
                rows = [row for row in rows if str(row.get(key) or "") <= str(value)]
            else:
                rows = [row for row in rows if row.get(key) in value]
        if self._limit is not None:
            rows = rows[: self._limit]
        if self.single:
            return SimpleNamespace(data=(rows[0] if rows else None))
        return SimpleNamespace(data=rows)


class _FakeClient:
    def __init__(self, task_rows=None):
        self.rows = {"ai_tasks": [dict(row) for row in (task_rows or [])]}

    def table(self, name):
        return _FakeQuery(self, name)


def _row_task(**overrides):
    row = {
        "id": 22,
        "owner_id": OWNER,
        "label": "Task #22",
        "status": "active",
        "version": 3,
        "schedule_type": "interval",
        "schedule": {"seconds": 600},
        "timezone": "UTC",
        "next_run_at": "2026-01-01T00:00:00+00:00",
        "actions": [{"name": "send_message", "arguments": {"text": ""}}],
        "notification_destination": {"chat_id": OWNER},
        "ai_instruction": INSTRUCTION,
        "model_routing": {
            "mode": "manual",
            "provider": "gemini",
            "model": LIVE_MODEL,
            "fallback": False,
            "fallback_scope": "same_provider",
            "fallbacks": [],
        },
        "created_at": "2025-12-01T00:00:00+00:00",
        "updated_at": "2025-12-01T00:00:00+00:00",
        "terminal_at": None,
    }
    row.update(overrides)
    return row


# ── provider double ────────────────────────────────────────────────────────


class _ScriptedProvider(BaseProvider):
    def __init__(self, name="p", model="primary", *, ok=False, ok_models=None):
        super().__init__(ProviderConfig(provider_name=name, enabled=True, default_model=model))
        self._name = name
        self._ok_models = set(ok_models or ())
        self.ok = ok
        self.calls: list[str] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_tools=True, supports_function_call=True, supports_json=True,
        )

    async def chat(self, messages, **kwargs):
        model = str(kwargs.get("model") or self._config.default_model or "")
        self.calls.append(model)
        if self.ok or model in self._ok_models:
            return ProviderResponse(text="ok", provider_name=self._name, success=True)
        return ProviderResponse(
            text="model not found",
            provider_name=self._name,
            success=False,
            metadata={"http_status": 404, "failure_type": "model_not_found"},
        )

    def initialize(self) -> None:
        return None

    def shutdown(self) -> None:
        return None

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    def health(self) -> dict[str, Any]:
        return {"healthy": True}


def _manager(*providers: _ScriptedProvider) -> ProviderManager:
    pm = ProviderManager()
    for provider in providers:
        pm.register_provider(provider)
    if providers:
        pm.switch_provider(providers[0].name)
    pm._fallback_chain = []
    return pm


def _manual(**overrides) -> dict[str, Any]:
    value = {
        "mode": "manual",
        "provider": "p",
        "model": "primary",
        "fallback": False,
    }
    value.update(overrides)
    return value


# ── stored route reads never depend on the catalog ────────────────────────


def test_stored_live_only_model_reads_without_any_catalog(empty_catalog):
    task = _task_from_row(_row_task())
    legacy_occurrence = SimpleNamespace(model_routing={})

    assert routing.routing_from_task(task)["model"] == LIVE_MODEL
    assert "fallbacks" not in task.model_routing
    assert "fallback_scope" not in task.model_routing
    assert TaskExecutionCoordinator._task_routing(
        legacy_occurrence, task
    )["model"] == LIVE_MODEL
    # The structural read names the pair; it does not substitute or reject it.
    assert routing.routing_for_manager(task.model_routing)["model"] == LIVE_MODEL


@pytest.mark.asyncio
async def test_stored_manual_route_survives_restart_and_due_query(empty_catalog):
    first = SupabaseTaskRepository(_FakeClient([_row_task()]), InMemoryTaskRepository())
    task = await first.get_task(OWNER, 22)
    assert task.model_routing["model"] == LIVE_MODEL

    # A fresh repository instance is the restart: only the durable row remains.
    restarted = SupabaseTaskRepository(_FakeClient([_row_task()]), InMemoryTaskRepository())
    due = await restarted.list_due_tasks(
        OWNER, datetime(2026, 1, 2, tzinfo=timezone.utc)
    )
    assert [item.id for item in due] == [22]
    assert due[0].model_routing["model"] == LIVE_MODEL
    legacy_occurrence = SimpleNamespace(model_routing={})
    assert TaskExecutionCoordinator._task_routing(
        legacy_occurrence, due[0]
    )["model"] == LIVE_MODEL


def test_catalog_unavailable_is_distinct_from_invalid_structure(empty_catalog):
    with pytest.raises(routing.TaskModelRoutingError) as unavailable:
        routing.normalize_routing(
            {"mode": "manual", "provider": "gemini", "model": LIVE_MODEL}
        )
    assert unavailable.value.reason == routing.ROUTING_REASON_CATALOG_UNAVAILABLE

    with pytest.raises(routing.TaskModelRoutingError) as invalid:
        routing.normalize_routing({"mode": "manual", "provider": "gemini"})
    assert invalid.value.reason == routing.ROUTING_REASON_INVALID


# ── precise failure taxonomy ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_invalid_model_routing_is_reported_without_a_provider_call():
    provider = _ScriptedProvider(ok=True)
    response = await _manager(provider).chat(
        [{"role": "user", "content": "hi"}],
        tools=[],
        routing={"mode": "manual", "provider": "p"},  # no model
    )

    assert response.success is False
    assert response.metadata["reason"] == routing.ROUTING_REASON_INVALID
    assert provider.calls == []


@pytest.mark.asyncio
async def test_not_registered_configured_provider_is_its_own_reason():
    response = await _manager(_ScriptedProvider(ok=True)).chat(
        [{"role": "user", "content": "hi"}],
        tools=[],
        routing=_manual(provider="gemini", model="gemini-2.5-flash"),
    )

    assert response.success is False
    assert response.metadata["reason"] == routing.ROUTING_REASON_NOT_REGISTERED
    assert response.metadata["fallback_exhausted"] is False


@pytest.mark.asyncio
async def test_cooling_provider_is_its_own_reason():
    provider = _ScriptedProvider(ok=True)
    manager = _manager(provider)
    manager._health.mark_cooling_down("p", 60)

    response = await manager.chat(
        [{"role": "user", "content": "hi"}], tools=[], routing=_manual(),
    )

    assert response.success is False
    assert response.metadata["reason"] == routing.ROUTING_REASON_COOLING_DOWN
    assert provider.calls == []
    assert response.metadata["fallback_exhausted"] is False


@pytest.mark.asyncio
async def test_attempted_pair_is_its_own_reason():
    response = await _manager(_ScriptedProvider(ok=True)).chat(
        [{"role": "user", "content": "hi"}],
        tools=[],
        routing=_manual(),
        attempted_candidates=[{"provider": "p", "model": "primary"}],
    )

    assert response.success is False
    assert response.metadata["reason"] == routing.ROUTING_REASON_ATTEMPTED
    assert response.metadata["fallback_exhausted"] is False


@pytest.mark.asyncio
async def test_disabled_fallback_ignores_legacy_list_and_is_not_exhaustion():
    provider = _ScriptedProvider(ok=False, ok_models={"backup"})
    manager = _manager(provider)
    manager.set_model_candidates("p", ["backup"])
    response = await manager.chat(
        [{"role": "user", "content": "hi"}],
        tools=[],
        routing=_manual(
            fallback=False,
            fallbacks=[{"provider": "p", "model": "backup"}],
        ),
    )

    assert response.success is False
    assert provider.calls == ["primary"]
    assert response.metadata["reason"] == routing.ROUTING_REASON_NO_CANDIDATE
    assert response.metadata["fallback_exhausted"] is False
    assert response.metadata["provider_matrix"][0]["outcome"] == "failed"


@pytest.mark.asyncio
async def test_actual_request_failure_is_its_own_reason():
    provider = _ScriptedProvider(ok=False)
    manager = _manager(provider)
    manager.set_model_candidates("p", ["backup"])
    response = await manager.chat(
        [{"role": "user", "content": "hi"}],
        tools=[],
        routing=_manual(
            fallback=True,
            fallbacks=[{"provider": "p", "model": "legacy-only"}],
        ),
    )

    assert response.success is False
    assert provider.calls == ["primary", "backup"]
    assert response.metadata["reason"] == routing.ROUTING_REASON_REQUEST_FAILED
    assert response.metadata["fallback_exhausted"] is True
    assert [
        entry["model"] for entry in response.metadata["provider_matrix"]
        if entry["outcome"] == "failed"
    ] == ["primary", "backup"]
    assert "configured_fallbacks" not in response.metadata["routing"]


@pytest.mark.asyncio
async def test_success_metadata_names_the_actual_model():
    provider = _ScriptedProvider(ok_models={"backup"}, ok=False)
    manager = _manager(provider)
    manager.set_model_candidates("p", ["backup"])
    response = await manager.chat(
        [{"role": "user", "content": "hi"}],
        tools=[],
        routing=_manual(
            fallback=True,
            fallbacks=[{"provider": "p", "model": "legacy-only"}],
        ),
    )

    assert response.success is True
    evidence = response.metadata["routing"]
    assert (evidence["actual_provider"], evidence["actual_model"]) == ("p", "backup")
    assert evidence["fallback_occurred"] is True
    assert "configured_fallbacks" not in evidence


# ── a failed execution persists the decision ───────────────────────────────


def _task_data():
    return {
        "label": "scheduled",
        "schedule_type": "once",
        "schedule": {"at": "2026-01-01T12:00:00", "timezone": "UTC"},
        "timezone": "UTC",
        "actions": [{"name": "send_message", "arguments": {"text": ""}}],
        "notification_destination": {},
        "ai_instruction": INSTRUCTION,
        "model_routing": _manual(),
    }


@pytest.mark.asyncio
async def test_failed_execution_persists_matrix_and_routing_reason():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_data())
    await repo.create_occurrence(OWNER, {
        "task_id": task.id,
        "occurrence_key": "k",
        "definition_version": task.version,
        "action_snapshot": [{"name": "send_message", "arguments": {"text": ""}}],
        "scheduled_for": datetime.now(timezone.utc),
    })
    await repo.claim_occurrence(OWNER, task.id, "k")
    occurrence = await repo.get_occurrence(OWNER, task.id, "k")
    coordinator = TaskExecutionCoordinator(
        repo, MagicMock(), OWNER, ToolContext(None, OWNER, "UTC"),
    )
    error = TaskPreparationError(
        "provider request failed",
        category="provider_failure",
        stage="provider_request",
        attempts=3,
        provider_attempts=[{
            "provider": "p", "model": "primary",
            "outcome": "failed", "category": "model_not_found",
        }],
        routing_evidence={
            "mode": "manual",
            "configured_provider": "p",
            "configured_model": "primary",
            "actual_provider": "",
            "actual_model": "",
            "fallback_enabled": False,
            "fallback_occurred": False,
            "fallback_reason": "",
            "attempts": [{
                "provider": "p", "model": "primary",
                "outcome": "failed", "category": "model_not_found",
            }],
        },
        provider_matrix=[{
            "provider": "p", "model": "primary",
            "outcome": "failed", "category": "model_not_found",
        }],
        routing_reason=routing.ROUTING_REASON_NO_CANDIDATE,
    )

    await coordinator.handle_failure(occurrence, error, action_count=1)
    stored = await repo.get_occurrence(OWNER, task.id, "k")
    metadata = stored.error_metadata

    assert stored.status == "failed"
    assert metadata["error_class"] == "provider_failure"
    assert metadata["failure_reason"] == routing.ROUTING_REASON_NO_CANDIDATE
    assert metadata["provider_matrix"][0]["category"] == "model_not_found"
    assert metadata["model_routing"]["configured_model"] == "primary"
    assert metadata["provider_attempts"][0]["model"] == "primary"


@pytest.mark.asyncio
async def test_coordinator_keeps_manager_evidence_on_preparation_failure():
    provider = _ScriptedProvider(ok=False)
    manager = _manager(provider)
    coordinator = TaskExecutionCoordinator(
        MagicMock(), MagicMock(), 1, MagicMock(),
        preparator=AIActionPreparator(manager),
    )

    with pytest.raises(TaskPreparationError) as caught:
        await coordinator._prepare_calls(
            TEMPLATES, INSTRUCTION, routing=_manual(),
        )

    error = caught.value
    assert error.category == "provider_failure"
    assert error.routing_reason == routing.ROUTING_REASON_NO_CANDIDATE
    assert error.provider_matrix[0]["model"] == "primary"
    assert error.routing_evidence["configured_model"] == "primary"
    # The shared attempt log proves the pair was asked once, not once per round.
    assert provider.calls == ["primary"]
    assert [entry["model"] for entry in error.provider_attempts] == ["primary"]


# ── mapping failures stay away from the transport fallback ────────────────


@pytest.mark.asyncio
async def test_mapping_error_is_not_a_supabase_transport_failure():
    fallback = InMemoryTaskRepository()
    await fallback.create_task(OWNER, _task_data())
    malformed = _row_task(actions=[])  # daily/interval task needs 1..5 actions
    repo = SupabaseTaskRepository(_FakeClient([malformed]), fallback)

    with pytest.raises(TaskRepositoryMappingError):
        await repo.get_task(OWNER, 22)
    with pytest.raises(TaskRepositoryMappingError):
        await repo.list_due_tasks(OWNER, datetime(2026, 1, 2, tzinfo=timezone.utc))

    # The successful query was NOT reported as an outage, and its answer was
    # not replaced by the in-memory store's unrelated task list.
    assert repo.fallback_active is False
    assert repo.fallback_reason == ""


@pytest.mark.asyncio
async def test_transport_failure_still_uses_the_fallback():
    fallback = InMemoryTaskRepository()
    await fallback.create_task(OWNER, _task_data())

    class _DownClient:
        def table(self, _name):
            raise RuntimeError("database unavailable")

    repo = SupabaseTaskRepository(_DownClient(), fallback)
    tasks = await repo.list_tasks(OWNER)

    assert [task.label for task in tasks] == ["scheduled"]
    assert repo.fallback_active is True


# ── occurrence snapshots are immutable ────────────────────────────────────


@pytest.mark.asyncio
async def test_occurrence_snapshot_is_deep_copied_and_immutable():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_data())
    snapshot = [{"name": "send_message", "arguments": {"text": "original"}}]
    occurrence = await repo.create_occurrence(OWNER, {
        "task_id": task.id,
        "occurrence_key": "k",
        "definition_version": task.version,
        "action_snapshot": snapshot,
        "scheduled_for": datetime.now(timezone.utc),
    })

    # The caller mutating its input, the returned record, or a copied dict
    # must never change the durable snapshot.
    snapshot[0]["arguments"]["text"] = "caller-mutated"
    occurrence.action_snapshot[0]["arguments"]["text"] = "record-mutated"
    occurrence.as_dict()["action_snapshot"].clear()

    stored = await repo.get_occurrence(OWNER, task.id, "k")
    assert stored.action_snapshot == [
        {"name": "send_message", "arguments": {"text": "original"}},
    ]

    with pytest.raises(ValueError, match="immutable occurrence field"):
        await repo.transition_occurrence(
            OWNER, task.id, "k", "running",
            action_snapshot=[{"name": "swapped", "arguments": {}}],
        )
