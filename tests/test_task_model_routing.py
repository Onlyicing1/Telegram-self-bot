"""Focused regression tests: durable task model-routing snapshots.

The live defect: every occurrence was created with ``model_routing = {}`` even
though the task carried a manual Gemini route, so execution never received the
owner's provider/model/fallback configuration. These tests pin the lifecycle:

    ai_tasks.model_routing
      -> occurrence creation (immutable copy)
      -> claim / retry / resume (untouched)
      -> ProviderManager (constraint, not a second router)
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from backend.ai.database.task_repository import InMemoryTaskRepository
from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.base.contract import BaseProvider, ProviderResponse
from backend.ai.providers.manager.manager import ProviderManager
from backend.ai.providers.registry.registry import ProviderRegistry
from backend.ai.task_execution import AIActionPreparator
from backend.ai.task_routing import (
    SCOPE_ANY_PROVIDER,
    SCOPE_SAME_PROVIDER,
    effective_model_routing,
    normalize_model_routing,
    plan_from_routing,
)

OWNER = 4242
MESSAGES = [{"role": "user", "content": "prepare"}]


def _route(**overrides: Any) -> dict[str, Any]:
    route = {
        "mode": "manual",
        "provider": "gemini",
        "model": "gemini-3.5-flash",
        "fallback": {"enabled": True, "scope": "same_provider", "candidates": []},
    }
    route.update(overrides)
    return route


def _task_payload(routing: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = {
        "label": "Write Hello",
        "schedule_type": "once",
        "schedule": {"at": "2026-12-10T12:00:00", "timezone": "UTC"},
        "timezone": "UTC",
        "actions": [{"name": "send_message", "arguments": {"text": "hi"}}],
        "notification_destination": {},
        "next_run_at": datetime.now(timezone.utc) - timedelta(seconds=1),
    }
    if routing is not None:
        payload["model_routing"] = routing
    return payload


def _occurrence(task_id: int, key: str = "k1") -> dict[str, Any]:
    return {
        "task_id": task_id,
        "occurrence_key": key,
        "definition_version": 1,
        "action_snapshot": [{"name": "send_message", "arguments": {"text": "hi"}}],
        "scheduled_for": datetime.now(timezone.utc),
    }


# ── Normalization ────────────────────────────────────────────────────────────


def test_task22_manual_route_and_empty_fallback_are_preserved_exactly():
    normalized = normalize_model_routing(_route())
    assert normalized["mode"] == "manual"
    assert normalized["provider"] == "gemini"
    assert normalized["model"] == "gemini-3.5-flash"
    assert normalized["fallback"] == {
        "enabled": True,
        "scope": SCOPE_SAME_PROVIDER,
        "candidates": [],
    }


def test_flat_fallback_aliases_and_candidate_forms_normalize():
    normalized = normalize_model_routing({
        "provider": "Gemini",
        "primary_model": "gemini-3.5-flash",
        "fallback_enabled": True,
        "fallback_scope": "any",
        "fallback_candidates": [
            "gemini-2.5-flash",
            {"provider": "openai", "model": "gpt-x"},
            "openai:gpt-y",
        ],
    })
    assert normalized["provider"] == "gemini"
    assert normalized["model"] == "gemini-3.5-flash"
    assert normalized["fallback"]["scope"] == SCOPE_ANY_PROVIDER
    assert normalized["fallback"]["candidates"] == [
        {"provider": "gemini", "model": "gemini-2.5-flash"},
        {"provider": "openai", "model": "gpt-x"},
        {"provider": "openai", "model": "gpt-y"},
    ]


def test_empty_routing_means_inherit_global_selection():
    assert normalize_model_routing({}) == {}
    assert normalize_model_routing({"mode": "inherit"}) == {}
    assert plan_from_routing({}) is None


def test_same_provider_scope_drops_other_providers_and_duplicates():
    plan = plan_from_routing({
        "provider": "gemini",
        "model": "g1",
        "fallback": {
            "enabled": True,
            "scope": "same_provider",
            "candidates": [
                {"provider": "gemini", "model": "g1"},
                {"provider": "gemini", "model": "g2"},
                {"provider": "openai", "model": "o1"},
                {"provider": "gemini", "model": "g2"},
            ],
        },
    })
    assert plan is not None
    assert list(plan.attempts()) == [("gemini", "g1"), ("gemini", "g2")]
    assert plan.out_of_scope == 1


def test_disabled_fallback_keeps_the_configured_pairs_but_attempts_none():
    plan = plan_from_routing({
        "provider": "gemini",
        "model": "g1",
        "fallback": {
            "enabled": False,
            "scope": "same_provider",
            "candidates": [{"provider": "gemini", "model": "g2"}],
        },
    })
    assert plan is not None
    assert list(plan.attempts()) == [("gemini", "g1")]
    assert plan.configured_candidate_count == 1


# ── Occurrence lifecycle ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_occurrence_receives_an_immutable_copy_of_the_task_route():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload(_route()))
    assert task.model_routing["provider"] == "gemini"

    occurrence = await repo.create_occurrence(OWNER, _occurrence(task.id), task=task)
    assert occurrence.model_routing == normalize_model_routing(_route())

    task.model_routing["provider"] = "openai"
    stored = await repo.get_occurrence(OWNER, task.id, "k1")
    assert stored.model_routing["provider"] == "gemini"


@pytest.mark.asyncio
async def test_retry_and_resume_never_rewrite_the_routing_snapshot():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload(_route()))
    await repo.create_occurrence(OWNER, _occurrence(task.id), task=task)
    claimed = await repo.claim_occurrence(OWNER, task.id, "k1")
    assert claimed is not None

    retried = await repo.transition_occurrence(
        OWNER, task.id, "k1", "retry_pending",
        retry_at=datetime.now(timezone.utc), attempt=2,
    )
    assert retried is not None
    assert retried.model_routing == normalize_model_routing(_route())

    claimed_again = await repo.claim_occurrence(OWNER, task.id, "k1")
    assert claimed_again is not None
    assert claimed_again.model_routing == normalize_model_routing(_route())

    succeeded = await repo.transition_occurrence(OWNER, task.id, "k1", "succeeded")
    assert succeeded is not None
    assert succeeded.model_routing == normalize_model_routing(_route())


@pytest.mark.asyncio
async def test_transition_refuses_to_overwrite_the_snapshot():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload(_route()))
    await repo.create_occurrence(OWNER, _occurrence(task.id), task=task)
    await repo.claim_occurrence(OWNER, task.id, "k1")

    with pytest.raises(ValueError, match="immutable occurrence field"):
        await repo.transition_occurrence(
            OWNER, task.id, "k1", "retry_pending",
            retry_at=datetime.now(timezone.utc),
            model_routing={"provider": "openai", "model": "o1"},
        )

    stored = await repo.get_occurrence(OWNER, task.id, "k1")
    assert stored.model_routing["provider"] == "gemini"


@pytest.mark.asyncio
async def test_existing_snapshot_is_unchanged_after_a_task_edit():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload(_route()))
    await repo.create_occurrence(OWNER, _occurrence(task.id), task=task)

    await repo.update_task(
        OWNER, task.id, task.version,
        {"model_routing": {"provider": "openai", "model": "o1"}},
    )
    stored = await repo.get_occurrence(OWNER, task.id, "k1")
    assert stored.model_routing["provider"] == "gemini"


@pytest.mark.asyncio
async def test_legacy_empty_snapshot_reads_the_task_route_without_writing_it():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload(_route()))
    occurrence = await repo.create_occurrence(
        OWNER, {**_occurrence(task.id), "model_routing": {}}, task=task,
    )
    assert occurrence.model_routing == {}

    assert effective_model_routing(occurrence, task) == normalize_model_routing(_route())
    stored = await repo.get_occurrence(OWNER, task.id, "k1")
    assert stored.model_routing == {}

    snapshot = type(occurrence)(
        **{**occurrence.as_dict(), "model_routing": normalize_model_routing(
            {"provider": "openai", "model": "o1"}
        )}
    )
    assert effective_model_routing(snapshot, task)["provider"] == "openai"


# ── ProviderManager: a constraint, never a second router ─────────────────────


class _FakeProvider(BaseProvider):
    PROVIDER_NAME = "fake"

    def __init__(self, name: str, model: str, *, fail_models: set[str] | None = None):
        super().__init__(ProviderConfig(provider_name=name, default_model=model, enabled=True))
        self._name = name
        self._fail_models = fail_models or set()
        self.calls: list[str] = []

    @property
    def name(self) -> str:  # type: ignore[override]
        return self._name

    def initialize(self) -> None: ...
    def shutdown(self) -> None: ...

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    def health(self) -> dict[str, Any]:
        return {"healthy": True, "configured": True, "enabled": True}

    async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> ProviderResponse:
        model = kwargs.get("model") or self._config.default_model
        self.calls.append(model)
        if model in self._fail_models:
            return ProviderResponse(
                text="request rejected", provider_name=self._name,
                success=False, metadata={"failure_type": "request"},
            )
        return ProviderResponse(text="ok", provider_name=self._name, success=True)


def _manager(*providers: BaseProvider) -> ProviderManager:
    registry = ProviderRegistry()
    for provider in providers:
        registry.register(provider)
    return ProviderManager(registry)


@pytest.mark.asyncio
async def test_manual_route_never_uses_an_unconfigured_provider():
    gemini = _FakeProvider("gemini", "default-g")
    other = _FakeProvider("openai", "default-o")
    manager = _manager(gemini, other)

    response = await manager.chat(MESSAGES, tools=[], routing=_route())

    assert response.success is True
    assert gemini.calls == ["gemini-3.5-flash"]
    assert other.calls == []
    assert response.metadata["task_routing"]["provider"] == "gemini"
    assert response.metadata["task_routing"]["empty_fallback"] is True


@pytest.mark.asyncio
async def test_empty_fallback_fails_without_silently_using_another_provider():
    gemini = _FakeProvider("gemini", "default-g", fail_models={"gemini-3.5-flash"})
    other = _FakeProvider("openai", "default-o")
    manager = _manager(gemini, other)

    response = await manager.chat(MESSAGES, tools=[], routing=_route())

    assert response.success is False
    assert gemini.calls == ["gemini-3.5-flash"]
    assert other.calls == []
    assert response.metadata["task_routing"]["empty_fallback"] is True
    assert response.metadata["fallback_exhausted"] is True


@pytest.mark.asyncio
async def test_same_provider_fallback_runs_once_in_order_and_skips_the_primary():
    gemini = _FakeProvider("gemini", "default-g", fail_models={"g1"})
    other = _FakeProvider("openai", "default-o")
    manager = _manager(gemini, other)
    route = {
        "provider": "gemini",
        "model": "g1",
        "fallback": {
            "enabled": True,
            "scope": "same_provider",
            "candidates": [
                {"provider": "gemini", "model": "g1"},
                {"provider": "gemini", "model": "g2"},
                {"provider": "openai", "model": "o1"},
                {"provider": "gemini", "model": "g2"},
            ],
        },
    }

    response = await manager.chat(MESSAGES, tools=[], routing=route)

    assert response.success is True
    assert gemini.calls == ["g1", "g2"]
    assert other.calls == []
    assert response.metadata["task_routing"]["out_of_scope_candidates"] == 1


@pytest.mark.asyncio
async def test_any_provider_scope_honours_the_configured_candidate():
    gemini = _FakeProvider("gemini", "default-g", fail_models={"g1"})
    other = _FakeProvider("openai", "default-o")
    manager = _manager(gemini, other)
    route = {
        "provider": "gemini",
        "model": "g1",
        "fallback": {
            "enabled": True,
            "scope": "any_provider",
            "candidates": [{"provider": "openai", "model": "o1"}],
        },
    }

    response = await manager.chat(MESSAGES, tools=[], routing=route)

    assert response.success is True
    assert gemini.calls == ["g1"]
    assert other.calls == ["o1"]
    assert response.metadata["fallback_from"] == "gemini"


@pytest.mark.asyncio
async def test_disabled_fallback_does_not_try_a_configured_candidate():
    gemini = _FakeProvider("gemini", "default-g", fail_models={"g1"})
    other = _FakeProvider("openai", "default-o")
    manager = _manager(gemini, other)
    route = {
        "provider": "gemini",
        "model": "g1",
        "fallback": {
            "enabled": False,
            "scope": "any_provider",
            "candidates": [{"provider": "openai", "model": "o1"}],
        },
    }

    response = await manager.chat(MESSAGES, tools=[], routing=route)

    assert response.success is False
    assert gemini.calls == ["g1"]
    assert other.calls == []


@pytest.mark.asyncio
async def test_unregistered_route_provider_fails_closed():
    manager = _manager(_FakeProvider("openai", "default-o"))

    response = await manager.chat(MESSAGES, tools=[], routing=_route())

    assert response.success is False
    assert response.metadata["provider_matrix"][0]["reason"] == "not_registered"


# ── Preparation uses the snapshot ────────────────────────────────────────────


class _CapturingManager:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> ProviderResponse:
        self.calls.append(kwargs)
        return ProviderResponse(
            text='{"actions": [{"name": "send_message", "arguments": {"text": "hi"}}]}',
            provider_name="gemini",
            success=True,
        )


@pytest.mark.asyncio
async def test_preparation_passes_the_routing_snapshot_to_the_manager():
    manager = _CapturingManager()
    preparator = AIActionPreparator(manager)

    prepared = await preparator.prepare(
        "say hi",
        [{"name": "send_message", "arguments": {"text": ""}}],
        owner_id=OWNER,
        tz_str="UTC",
        routing=_route(),
    )

    assert prepared == [{"name": "send_message", "arguments": {"text": "hi"}}]
    assert manager.calls[0]["routing"] == normalize_model_routing(_route())


@pytest.mark.asyncio
async def test_preparation_without_a_snapshot_keeps_global_routing():
    manager = _CapturingManager()
    preparator = AIActionPreparator(manager)

    await preparator.prepare(
        "say hi",
        [{"name": "send_message", "arguments": {"text": ""}}],
        owner_id=OWNER,
        tz_str="UTC",
    )

    assert "routing" not in manager.calls[0]


# ── Non-idempotent action: routing never turns it into a retry ───────────────


@pytest.mark.asyncio
async def test_routed_non_idempotent_send_is_not_retried_after_an_uncertain_timeout():
    from unittest.mock import AsyncMock, MagicMock

    from backend.ai.task_execution import TaskExecutionCoordinator
    from backend.ai.tools.executor import ToolExecutor
    from backend.ai.tools.message import SendMessageTool
    from backend.ai.tools.registry import ToolRegistry
    from backend.ai.tools.context import ToolContext
    from backend.telegram_api.exceptions import TelegramTimeoutError

    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload(_route()))
    occurrence = await repo.create_occurrence(OWNER, _occurrence(task.id), task=task)
    assert occurrence.model_routing == normalize_model_routing(_route())

    telegram = MagicMock()
    telegram.send_message = AsyncMock(side_effect=TelegramTimeoutError("send timed out"))
    ctx = ToolContext(telegram=telegram, owner_id=OWNER, tz_str="UTC")
    registry = ToolRegistry()
    registry.register(SendMessageTool(ctx))
    coordinator = TaskExecutionCoordinator(repo, ToolExecutor(registry, ctx), OWNER, ctx)

    claimed = await repo.claim_occurrence(OWNER, task.id, "k1")
    result = await coordinator.execute(claimed)

    assert result.status == "failed"
    assert result.error == "action_side_effect_uncertain"
    assert telegram.send_message.await_count == 1
    stored = await repo.get_occurrence(OWNER, task.id, "k1")
    assert stored.model_routing == normalize_model_routing(_route())
    assert await repo.claim_occurrence(OWNER, task.id, "k1") is None
