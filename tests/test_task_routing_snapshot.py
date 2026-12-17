"""Occurrence model-routing snapshot: lifecycle and shared-pool behavior.

Upstream already stores and uses a per-task routing definition. This suite
pins the missing persistence step:

    ai_tasks.model_routing
      -> occurrence creation (immutable copy)
      -> claim / retry / resume (untouched)
      -> execution (snapshot wins; legacy {} reads the task row)

It also pins the provider contract the snapshot relies on: an enabled fallback
uses only eligible shared Model Testing candidates (legacy task lists are
ignored), and a pair already attempted in the same execution must never be
asked again.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.ai import task_model_routing as routing_contract
from backend.ai.database.task_repository import InMemoryTaskRepository
from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.base.contract import BaseProvider, ProviderResponse
from backend.ai.providers.manager.manager import ProviderManager
from backend.ai.providers.registry.registry import ProviderRegistry
from backend.ai.task_execution import AIActionPreparator, TaskExecutionCoordinator

OWNER = 4242
MESSAGES = [{"role": "user", "content": "prepare"}]


def _routing(**overrides: Any) -> dict[str, Any]:
    value = {
        "mode": "manual",
        "provider": "gemini",
        "model": "gemini-3.5-flash",
        "fallback": True,
        "fallback_scope": "same_provider",
        "fallbacks": [],
    }
    value.update(overrides)
    return value


@pytest.fixture(autouse=True)
def _accept_catalog_pairs(monkeypatch):
    monkeypatch.setattr(
        routing_contract, "valid_pair", lambda provider, model: True
    )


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


def _normalized() -> dict[str, Any]:
    # Reading a STORED route never depends on definition-time validation, and
    # legacy fallback list/scope fields are dropped.
    return routing_contract.normalize_routing(_routing(), require_catalog=False)


# ── Definition and occurrence lifecycle ──────────────────────────────────────


def test_a_legacy_fallback_route_stays_readable_without_list_or_scope():
    normalized = _normalized()
    assert normalized == {
        "mode": "manual",
        "provider": "gemini",
        "model": "gemini-3.5-flash",
        "fallback": True,
    }
    assert "fallback_scope" not in normalized
    assert "fallbacks" not in normalized

    # New definitions use the same canonical toggle-only route.
    assert routing_contract.normalize_routing(_routing()) == normalized


@pytest.mark.asyncio
async def test_occurrence_receives_an_immutable_copy_at_creation():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload(_routing()))
    assert task.model_routing == _normalized()

    occurrence = await repo.create_occurrence(OWNER, _occurrence(task.id), task=task)
    assert occurrence.model_routing == _normalized()

    task.model_routing["provider"] = "openai"
    stored = await repo.get_occurrence(OWNER, task.id, "k1")
    assert stored.model_routing["provider"] == "gemini"


@pytest.mark.asyncio
async def test_retry_and_resume_never_rewrite_the_snapshot():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload(_routing()))
    await repo.create_occurrence(OWNER, _occurrence(task.id), task=task)
    await repo.claim_occurrence(OWNER, task.id, "k1")

    retried = await repo.transition_occurrence(
        OWNER, task.id, "k1", "retry_pending",
        retry_at=datetime.now(timezone.utc), attempt=2,
    )
    assert retried.model_routing == _normalized()

    await repo.claim_occurrence(OWNER, task.id, "k1")
    succeeded = await repo.transition_occurrence(OWNER, task.id, "k1", "succeeded")
    assert succeeded.model_routing == _normalized()


@pytest.mark.asyncio
async def test_transition_refuses_to_overwrite_the_snapshot():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload(_routing()))
    await repo.create_occurrence(OWNER, _occurrence(task.id), task=task)
    await repo.claim_occurrence(OWNER, task.id, "k1")

    with pytest.raises(ValueError, match="immutable occurrence field"):
        await repo.transition_occurrence(
            OWNER, task.id, "k1", "retry_pending",
            retry_at=datetime.now(timezone.utc),
            model_routing=_routing(provider="openai", model="gpt-x"),
        )

    stored = await repo.get_occurrence(OWNER, task.id, "k1")
    assert stored.model_routing["provider"] == "gemini"


@pytest.mark.asyncio
async def test_existing_snapshot_is_unchanged_after_a_task_edit():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload(_routing()))
    await repo.create_occurrence(OWNER, _occurrence(task.id), task=task)

    changed = await repo.update_task(
        OWNER, task.id, task.version,
        {"model_routing": _routing(provider="openai", model="gpt-x")},
    )
    assert changed.model_routing["provider"] == "openai"

    stored = await repo.get_occurrence(OWNER, task.id, "k1")
    assert stored.model_routing["provider"] == "gemini"


@pytest.mark.asyncio
async def test_legacy_empty_snapshot_reads_the_task_without_writing_it_back():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload(_routing()))
    occurrence = await repo.create_occurrence(
        OWNER, {**_occurrence(task.id), "model_routing": {}}, task=task,
    )
    assert occurrence.model_routing == {}

    resolved = TaskExecutionCoordinator._task_routing(occurrence, task)
    assert resolved == _normalized()
    stored = await repo.get_occurrence(OWNER, task.id, "k1")
    assert stored.model_routing == {}


@pytest.mark.asyncio
async def test_snapshot_wins_over_a_changed_task_route():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload(_routing()))
    occurrence = await repo.create_occurrence(OWNER, _occurrence(task.id), task=task)

    task.model_routing = routing_contract.normalize_routing(
        _routing(provider="openai", model="gpt-x"), require_catalog=False
    )
    resolved = TaskExecutionCoordinator._task_routing(occurrence, task)
    assert resolved["provider"] == "gemini"


@pytest.mark.asyncio
async def test_auto_task_stores_no_route_and_creates_an_empty_snapshot():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload())
    assert task.model_routing == {}

    occurrence = await repo.create_occurrence(OWNER, _occurrence(task.id), task=task)
    assert occurrence.model_routing == {}
    assert TaskExecutionCoordinator._task_routing(occurrence, task) is None


# ── Preparation and provider contract ────────────────────────────────────────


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
async def test_preparation_receives_the_snapshot():
    manager = _CapturingManager()
    preparator = AIActionPreparator(manager)

    prepared = await preparator.prepare(
        "say hi",
        [{"name": "send_message", "arguments": {"text": ""}}],
        owner_id=OWNER,
        tz_str="UTC",
        routing=_normalized(),
    )

    assert prepared == [{"name": "send_message", "arguments": {"text": "hi"}}]
    assert manager.calls[0]["routing"] == _normalized()


def test_empty_fallback_lists_only_the_primary_pair():
    assert routing_contract.routing_pairs(_normalized()) == [
        ("gemini", "gemini-3.5-flash")
    ]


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
async def test_empty_fallback_never_uses_an_unconfigured_provider():
    gemini = _FakeProvider("gemini", "default-g", fail_models={"gemini-3.5-flash"})
    other = _FakeProvider("openai", "default-o")
    manager = _manager(gemini, other)

    response = await manager.chat(MESSAGES, tools=[], routing=_normalized())

    assert response.success is False
    assert gemini.calls == ["gemini-3.5-flash"]
    assert other.calls == []
    evidence = response.metadata["routing"]
    assert "configured_fallbacks" not in evidence
    assert "fallback_scope" not in evidence
    assert evidence["fallback_occurred"] is False


@pytest.mark.asyncio
async def test_already_attempted_pair_is_excluded_from_the_same_execution():
    gemini = _FakeProvider("gemini", "default-g")
    other = _FakeProvider("openai", "default-o")
    manager = _manager(gemini, other)

    response = await manager.chat(
        MESSAGES,
        tools=[],
        routing=_normalized(),
        attempted_candidates=[{"provider": "gemini", "model": "gemini-3.5-flash"}],
    )

    assert response.success is False
    assert gemini.calls == []
    assert other.calls == []
    assert response.metadata["routing"]["attempts"][0]["reason"] == "attempted_in_this_execution"


@pytest.mark.asyncio
async def test_cross_provider_fallback_uses_only_the_configured_candidate():
    gemini = _FakeProvider("gemini", "default-g", fail_models={"gemini-3.5-flash"})
    other = _FakeProvider("openai", "default-o")
    manager = _manager(gemini, other)
    route = _routing(
        fallback_scope="cross_provider",
        fallbacks=[{"provider": "openai", "model": "gpt-x"}],
    )

    response = await manager.chat(MESSAGES, tools=[], routing=route)

    # The legacy configured fallback is ignored. Without a shared tested
    # candidate, Automatic Fallback has no alternative to try.
    assert response.success is False
    assert gemini.calls == ["gemini-3.5-flash"]
    assert other.calls == []
    evidence = response.metadata["routing"]
    assert "configured_fallbacks" not in evidence
    assert evidence["fallback_occurred"] is False


@pytest.mark.asyncio
async def test_cross_provider_fallback_uses_only_an_eligible_shared_candidate():
    gemini = _FakeProvider("gemini", "default-g", fail_models={"gemini-3.5-flash"})
    other = _FakeProvider("openai", "default-o")
    manager = _manager(gemini, other)
    manager.set_model_candidates("openai", ["gpt-x"])
    route = _routing(
        fallback_scope="cross_provider",
        fallbacks=[{"provider": "openai", "model": "gpt-x"}],
    )

    response = await manager.chat(MESSAGES, tools=[], routing=route)

    assert response.success is True
    assert gemini.calls == ["gemini-3.5-flash"]
    assert other.calls == ["gpt-x"]
    assert response.metadata["routing"]["fallback_occurred"] is True


# ── Non-idempotent send never retried ────────────────────────────────────────


@pytest.mark.asyncio
async def test_routed_send_is_not_retried_after_an_uncertain_timeout():
    from backend.ai.tools.context import ToolContext
    from backend.ai.tools.executor import ToolExecutor
    from backend.ai.tools.message import SendMessageTool
    from backend.ai.tools.registry import ToolRegistry
    from backend.telegram_api.exceptions import TelegramTimeoutError

    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload(_routing()))
    occurrence = await repo.create_occurrence(OWNER, _occurrence(task.id), task=task)
    assert occurrence.model_routing == _normalized()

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
    assert stored.model_routing == _normalized()
    assert await repo.claim_occurrence(OWNER, task.id, "k1") is None
