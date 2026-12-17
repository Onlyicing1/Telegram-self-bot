"""Manual task routing with the shared Model Testing fallback pool.

A manual route stores only the primary plus Automatic Fallback on/off. When
enabled (and the global Automatic Fallback switch is on), the ProviderManager
tries the primary and then eligible shared Model Testing AVAILABLE candidates.
Legacy stored fallback lists are ignored. Ineligible candidates are skipped
with precise reasons, model-scoped quarantine keeps sibling models eligible,
attempts stay bounded, and prepare-ahead/scheduled execution persists the
bounded routing record in mutable ``result_metadata``.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock

import pytest

from backend.ai import fallback_settings
from backend.ai.database.task_repository import InMemoryTaskRepository
from backend.ai.providers.base.capabilities import ProviderCapabilities
from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.base.contract import BaseProvider, ProviderResponse
from backend.ai.providers.manager import manager as manager_module
from backend.ai.providers.manager.health import ProviderHealthState
from backend.ai.providers.manager.manager import ProviderManager
from backend.ai.task_execution import AIActionPreparator, TaskExecutionCoordinator
from backend.ai.task_scheduler import TaskScheduler, occurrence_key
from backend.ai.tools.base import PermissionLevel, ToolResult
from backend.ai.tools.context import ToolContext
from backend.ai.tools.executor import ToolExecutor
from backend.ai.tools.registry import ToolRegistry

OWNER = 9201
MESSAGES = [{"role": "user", "content": "PRIVATE_PROMPT_TEXT_DO_NOT_LOG"}]
SECRET_KEY = "SECRET_API_KEY_VALUE_DO_NOT_LOG"
INSTRUCTION = "Write exactly 10 characters of dialogue"
VALID_CONTENT = "abcdefghij"
VALID_JSON = (
    '{"actions": [{"name": "set_bio", "arguments": {"text": "' + VALID_CONTENT + '"}}]}'
)


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch):
    fallback_settings.reset_for_tests()
    monkeypatch.setattr(manager_module, "_RETRY_BACKOFF_SECONDS", 0.0)
    yield
    fallback_settings.reset_for_tests()


def _ok(text: str = "ok") -> ProviderResponse:
    return ProviderResponse(text=text, provider_name="", success=True)


def _fail(category: str = "model_not_found", **meta: Any) -> ProviderResponse:
    payload: dict[str, Any] = {"failure_type": category, **meta}
    if category == "model_not_found":
        payload.setdefault("http_status", 404)
    return ProviderResponse(
        text=category, provider_name="", success=False, metadata=payload,
    )


class _Provider(BaseProvider):
    def __init__(
        self,
        name: str,
        model: str = "primary",
        *,
        responses: dict[str, list[ProviderResponse]] | None = None,
        supports_tools: bool = True,
        enabled: bool = True,
        health_override: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            ProviderConfig(
                provider_name=name, enabled=enabled, default_model=model,
                api_key=SECRET_KEY,
            )
        )
        self._name = name
        self._responses = {
            key: list(value) for key, value in (responses or {}).items()
        }
        self._supports_tools = supports_tools
        self._health_override = health_override
        self.calls: list[str] = []

    @property
    def name(self) -> str:  # type: ignore[override]
        return self._name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_tools=self._supports_tools,
            supports_function_call=self._supports_tools,
            supports_json=True,
        )

    async def chat(self, messages, **kwargs: Any) -> ProviderResponse:
        model = str(kwargs.get("model") or self._config.default_model or "")
        self.calls.append(model)
        queue = self._responses.get(model)
        if not queue:
            queue = self._responses.get("*")
        if queue:
            raw = queue.pop(0)
            return ProviderResponse(
                text=raw.text,
                provider_name=self._name,
                success=raw.success,
                metadata=dict(raw.metadata or {}),
                tool_calls=raw.tool_calls,
            )
        return ProviderResponse(text="ok", provider_name=self._name, success=True)

    def initialize(self) -> None:
        return None

    def shutdown(self) -> None:
        return None

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    def health(self) -> dict[str, Any]:
        if self._health_override is not None:
            return dict(self._health_override)
        if not self._config.enabled:
            return {"healthy": False, "provider": self._name, "reason": "disabled"}
        return {"healthy": True, "provider": self._name, "enabled": True}


def _manager(*providers: _Provider) -> ProviderManager:
    pm = ProviderManager()
    for provider in providers:
        pm.register_provider(provider)
    if providers:
        pm.switch_provider(providers[0].name)
    pm._fallback_chain = []
    return pm


def _route(
    provider: str = "p",
    model: str = "primary",
    *,
    fallback: bool = True,
    fallbacks: list[tuple[str, str]] | None = None,
    scope: str | None = None,
) -> dict[str, Any]:
    route: dict[str, Any] = {
        "mode": "manual",
        "provider": provider,
        "model": model,
        "fallback": fallback,
    }
    if scope is not None:
        route["fallback_scope"] = scope
    if fallbacks is not None:
        route["fallbacks"] = [
            {"provider": p, "model": m} for p, m in fallbacks
        ]
    return route


def _skipped_reasons(response: ProviderResponse) -> dict[tuple[str, str], str]:
    return {
        (entry.get("provider"), entry.get("model")): entry.get("reason")
        for entry in (response.metadata or {}).get("provider_matrix", [])
        if entry.get("outcome") == "skipped"
    }


# ── Candidate order and the shared pool ─────────────────────────────────────


@pytest.mark.asyncio
async def test_manual_order_is_primary_then_shared_pool_ignoring_legacy_list():
    primary = _Provider(
        "p", "primary",
        responses={
            "primary": [_fail()],
            "explicit-legacy": [_ok("should-never-run")],
            "shared-p": [_fail()],
        },
    )
    other = _Provider("q", "configured", responses={"shared-q": [_ok("served")]})
    pm = _manager(primary, other)
    pm.set_model_candidates("p", ["primary", "shared-p"])
    pm.set_model_candidates("q", ["shared-q"])

    response = await pm.chat(
        MESSAGES,
        tools=[],
        routing=_route(
            "p", "primary", fallback=True,
            fallbacks=[("p", "explicit-legacy")],
        ),
    )

    assert response.success is True
    assert primary.calls == ["primary", "shared-p"]
    assert other.calls == ["shared-q"]
    evidence = response.metadata["routing"]
    assert "configured_fallbacks" not in evidence
    assert "fallback_scope" not in evidence
    assert (evidence["actual_provider"], evidence["actual_model"]) == ("q", "shared-q")
    assert evidence["fallback_occurred"] is True
    assert [
        (entry["provider"], entry["model"], entry["outcome"])
        for entry in evidence["attempts"]
    ] == [
        ("p", "primary", "failed"),
        ("p", "shared-p", "failed"),
        ("q", "shared-q", "success"),
    ]


@pytest.mark.asyncio
async def test_enabled_task_fallback_is_primary_only_when_global_automatic_fallback_off():
    gemini = _Provider(
        "gemini", "default-gemini",
        responses={"gemini-3.5-flash": [_fail("rate_limited", http_status=429)]},
    )
    openai = _Provider(
        "openai", "default-openai", responses={"gpt-tested": [_ok("served")]},
    )
    pm = _manager(gemini, openai)
    pm.set_model_candidates("openai", ["gpt-tested"])
    pm.apply_fallback_settings(
        {"enabled": False, "failure_threshold": 5, "quarantine_seconds": 600}
    )

    response = await pm.chat(
        MESSAGES, tools=[], routing=_route("gemini", "gemini-3.5-flash"),
    )

    assert response.success is False
    assert gemini.calls == ["gemini-3.5-flash"]
    assert openai.calls == []
    evidence = response.metadata["routing"]
    assert "configured_fallbacks" not in evidence
    assert evidence["automatic_fallback_enabled"] is False
    assert evidence["fallback_enabled"] is True
    assert evidence["fallback_occurred"] is False
    assert evidence["actual_model"] == ""


@pytest.mark.asyncio
async def test_manual_fallback_off_does_not_use_shared_pool_when_auto_fallback_off():
    primary = _Provider(
        "p", "primary",
        responses={"primary": [_fail()], "backup": [_ok()]},
    )
    pm = _manager(primary)
    pm.set_model_candidates("p", ["backup"])
    pm.apply_fallback_settings(
        {"enabled": False, "failure_threshold": 5, "quarantine_seconds": 600}
    )

    response = await pm.chat(
        MESSAGES, tools=[], routing=_route("p", "primary", fallback=False),
    )

    assert response.success is False
    assert primary.calls == ["primary"]


# ── Ineligible candidates and precise skip reasons ──────────────────────────


@pytest.mark.asyncio
async def test_ineligible_candidates_are_skipped_with_distinct_reasons():
    primary = _Provider("p", "primary", responses={"primary": [_fail()]})
    disabled = _Provider("disabled", "default", enabled=False)
    noauth = _Provider(
        "noauth", "default",
        health_override={"healthy": False, "reason": "no API key"},
    )
    sick = _Provider(
        "sick", "default",
        health_override={"healthy": False, "reason": "upstream down"},
    )
    cool = _Provider("cool", "default")
    quar = _Provider("quar", "default")
    notool = _Provider("notool", "default", supports_tools=False)
    blocked = _Provider("blocked", "default")
    mcool = _Provider("mcool", "default")
    tcompat = _Provider("tcompat", "default")
    good = _Provider("good", "default", responses={"m-good": [_ok("served")]})
    providers = (
        primary, disabled, noauth, sick, cool, quar,
        notool, blocked, mcool, tcompat, good,
    )
    pm = _manager(*providers)
    for provider in providers:
        if provider is primary:
            continue
        pm.set_model_candidates(provider.name, [f"m-{provider.name}"])
    pm.set_model_candidates("blocked", ["m-quarantined"])
    pm.set_model_candidates("mcool", ["m-cool2"])
    pm.set_model_candidates("tcompat", ["m-toolbad"])
    pm.set_model_candidates("good", ["m-good"])
    pm.apply_fallback_settings(
        {"enabled": True, "failure_threshold": 2, "quarantine_seconds": 600}
    )
    pm._health.mark_cooling_down("cool", 60)
    pm._health.record_failure("quar", "server", None)
    pm._health.record_failure("quar", "server", None)
    pm._health.record_model_failure("blocked", "m-quarantined", "timeout")
    pm._health.record_model_failure("blocked", "m-quarantined", "timeout")
    pm._mark_model_cooling("mcool", "m-cool2", 60, "rate_limited")
    pm._mark_tool_incompatible("tcompat", "m-toolbad")

    response = await pm.chat(
        MESSAGES, tools=[{"name": "x"}], routing=_route("p", "primary"),
    )

    assert response.success is True
    assert good.calls == ["m-good"]
    reasons = _skipped_reasons(response)
    assert reasons[("disabled", "m-disabled")] == "disabled"
    assert reasons[("noauth", "m-noauth")] == "credentials_missing"
    assert reasons[("sick", "m-sick")] == "unhealthy"
    assert reasons[("cool", "m-cool")] == "cooling_down"
    assert reasons[("quar", "m-quar")] == "quarantined"
    assert reasons[("notool", "m-notool")] == "capability=no_tool_calls"
    assert reasons[("blocked", "m-quarantined")] == "quarantined"
    assert reasons[("mcool", "m-cool2")] == "cooling_down"
    assert reasons[("tcompat", "m-toolbad")] == "model=m-toolbad:tool_incompatible"


@pytest.mark.asyncio
async def test_provider_skip_reasons_are_returned_when_no_candidate_remains():
    disabled = _Provider("p", "primary", enabled=False)
    pm = _manager(disabled)
    pm.set_model_candidates("p", ["shared"])

    response = await pm.chat(MESSAGES, tools=[], routing=_route("p", "primary"))

    assert response.success is False
    assert response.metadata["reason"] == "disabled"
    assert response.metadata["fallback_exhausted"] is False
    assert "disabled" in response.metadata["exhaustion_reasons"]


# ── Model-scoped quarantine, exclusions, bounds ─────────────────────────────


@pytest.mark.asyncio
async def test_model_quarantine_keeps_provider_and_sibling_model_eligible():
    provider = _Provider(
        "p", "primary",
        responses={"primary": [_fail()], "sibling": [_ok("served")]},
    )
    pm = _manager(provider)
    pm.set_model_candidates("p", ["sibling"])
    pm.apply_fallback_settings(
        {"enabled": True, "failure_threshold": 1, "quarantine_seconds": 600}
    )
    pm._health.record_model_failure("p", "primary", "rate_limited", 30)

    response = await pm.chat(MESSAGES, tools=[], routing=_route("p", "primary"))

    assert response.success is True
    assert provider.calls == ["sibling"]
    assert pm._health.state("p") == ProviderHealthState.HEALTHY
    assert pm._health.model_state("p", "primary") == ProviderHealthState.QUARANTINED
    assert _skipped_reasons(response)[("p", "primary")] == "quarantined"


@pytest.mark.asyncio
async def test_already_attempted_shared_candidate_is_not_asked_again():
    provider = _Provider(
        "p", "primary",
        responses={"primary": [_fail()], "shared": [_ok("served")]},
    )
    pm = _manager(provider)
    pm.set_model_candidates("p", ["shared"])

    response = await pm.chat(
        MESSAGES,
        tools=[],
        routing=_route("p", "primary"),
        attempted_candidates=[{"provider": "p", "model": "shared"}],
    )

    assert response.success is False
    assert provider.calls == ["primary"]
    assert _skipped_reasons(response)[("p", "shared")] == "attempted_in_this_execution"


@pytest.mark.asyncio
async def test_shared_pool_attempts_are_bounded(caplog):
    shared_models = [f"m{index}" for index in range(1, 7)]
    provider = _Provider(
        "p", "primary",
        responses={
            "primary": [_fail()],
            **{model: [_fail()] for model in shared_models},
        },
    )
    pm = _manager(provider)
    pm.set_model_candidates("p", shared_models)

    with caplog.at_level("INFO", logger=manager_module.__name__):
        response = await pm.chat(MESSAGES, tools=[], routing=_route("p", "primary"))

    assert response.success is False
    assert provider.calls == ["primary"] + shared_models[: manager_module._MAX_SHARED_ROUTING_CANDIDATES]
    meta = response.metadata
    assert meta["reason"] == "provider_request_failed"
    assert meta["fallback_exhausted"] is True
    assert len(meta["attempted_candidates"]) == 1 + manager_module._MAX_SHARED_ROUTING_CANDIDATES
    log_text = "\n".join(record.getMessage() for record in caplog.records)
    assert "TASK_MODEL_ROUTING_POOL" in log_text
    assert "TASK_MODEL_ROUTING_CANDIDATE" in log_text
    assert "truncated=1" in log_text
    assert "PRIVATE_PROMPT_TEXT_DO_NOT_LOG" not in log_text
    assert SECRET_KEY not in log_text


@pytest.mark.asyncio
async def test_routing_logs_and_exhaustion_reasons_are_bounded_and_content_free(caplog):
    primary = _Provider("p", "primary", responses={"primary": [_fail()]})
    disabled = _Provider("disabled", "default", enabled=False)
    pm = _manager(primary, disabled)
    pm.set_model_candidates("disabled", ["m-disabled"])

    with caplog.at_level("INFO", logger=manager_module.__name__):
        response = await pm.chat(MESSAGES, tools=[], routing=_route("p", "primary"))

    assert response.success is False
    assert response.metadata["exhaustion_reasons"] == ["disabled"]
    assert _skipped_reasons(response)[("disabled", "m-disabled")] == "disabled"
    log_text = "\n".join(record.getMessage() for record in caplog.records)
    assert "TASK_MODEL_ROUTING_POOL provider=p model=primary" in log_text
    assert (
        "TASK_MODEL_ROUTING_CANDIDATE provider=p model=primary "
        "source=configured decision=eligible"
    ) in log_text
    assert (
        "TASK_MODEL_ROUTING_CANDIDATE provider=disabled model=m-disabled "
        "source=shared decision=skipped reason=disabled"
    ) in log_text
    assert "PRIVATE_PROMPT_TEXT_DO_NOT_LOG" not in log_text
    assert SECRET_KEY not in log_text


# ── Prepare-ahead evidence and scheduled execution ──────────────────────────


def _task_payload(next_run_at: datetime | None = None) -> dict[str, Any]:
    return {
        "label": "Update Bio",
        "schedule_type": "interval",
        "schedule": {"seconds": 120},
        "timezone": "UTC",
        "next_run_at": next_run_at,
        "actions": [{"name": "set_bio", "arguments": {"text": ""}}],
        "notification_destination": {"chat_id": OWNER},
        "ai_instruction": INSTRUCTION,
        "model_routing": _route("gemini", "gemini-3.5-flash"),
    }


def _fallback_manager(calls: int = 1) -> tuple[ProviderManager, _Provider, _Provider]:
    gemini = _Provider(
        "gemini", "default-gemini",
        responses={"gemini-3.5-flash": [_fail() for _ in range(calls)]},
    )
    openai = _Provider(
        "openai", "default-openai",
        responses={"gpt-tested": [_ok(VALID_JSON) for _ in range(calls)]},
    )
    pm = _manager(gemini, openai)
    pm.set_model_candidates("openai", ["gpt-tested"])
    return pm, gemini, openai


@pytest.mark.asyncio
async def test_prepare_ahead_persists_routing_evidence_in_mutable_result_metadata():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload())
    boundary = datetime.now(timezone.utc) + timedelta(seconds=60)
    occurrence = await repo.create_occurrence(
        OWNER,
        {
            "task_id": task.id,
            "occurrence_key": "k",
            "definition_version": task.version,
            "action_snapshot": task.actions,
            "scheduled_for": boundary,
        },
        task=task,
    )
    snapshot = dict(occurrence.model_routing)
    pm, gemini, openai = _fallback_manager()
    coordinator = TaskExecutionCoordinator(
        repo, MagicMock(), OWNER, ToolContext(None, OWNER, "UTC"),
        preparator=AIActionPreparator(pm),
    )

    prepared = await coordinator.prepare_ahead(occurrence)

    assert prepared == [{"name": "set_bio", "arguments": {"text": VALID_CONTENT}}]
    assert gemini.calls == ["gemini-3.5-flash"]
    assert openai.calls == ["gpt-tested"]
    stored = await repo.get_occurrence(OWNER, task.id, "k")
    assert stored.status == "claimed"
    assert stored.preparation_metadata["kind"] == "prepared_action"
    assert stored.preparation_metadata["action"]["arguments"]["text"] == VALID_CONTENT
    record = stored.result_metadata["model_routing"]
    assert record["configured_model"] == "gemini-3.5-flash"
    assert record["actual_provider"] == "openai"
    assert record["actual_model"] == "gpt-tested"
    assert record["fallback_occurred"] is True
    assert [(item["provider"], item["model"]) for item in record["attempts"]] == [
        ("gemini", "gemini-3.5-flash"), ("openai", "gpt-tested"),
    ]
    # The immutable occurrence snapshot is unchanged.
    assert stored.model_routing == snapshot

    # A second prepare-ahead is idempotent and makes no provider call.
    assert await coordinator.prepare_ahead(stored) is None
    assert gemini.calls == ["gemini-3.5-flash"]
    assert openai.calls == ["gpt-tested"]


class _FakeBioTool:
    name = "set_bio"
    permission_level = PermissionLevel.READ_WRITE
    long_running = False
    safe = True
    return_type = "object"
    description = "set bio"
    parameters = {}

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, context, arguments):
        self.calls.append(("set_bio", dict(arguments)))
        return ToolResult(True, "ok")


async def _drain_preparations(scheduler: TaskScheduler) -> None:
    pending = [task for task in scheduler._preparations.values() if not task.done()]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_scheduled_wake_executes_shared_fallback_and_prepares_next_boundary():
    boundary = datetime.now(timezone.utc) + timedelta(seconds=61)
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_payload(next_run_at=boundary))
    tool = _FakeBioTool()
    registry = ToolRegistry()
    registry.register(tool)
    context = ToolContext(None, OWNER, "UTC")
    pm, gemini, openai = _fallback_manager(calls=2)
    coordinator = TaskExecutionCoordinator(
        repo, ToolExecutor(registry, context), OWNER, context,
        preparator=AIActionPreparator(pm),
    )
    scheduler = TaskScheduler(repo, OWNER, execution_coordinator=coordinator)

    assert await scheduler.run_once(boundary) == 1
    await _drain_preparations(scheduler)
    await scheduler.stop()

    # The due occurrence executed exactly once through the shared fallback.
    assert tool.calls == [("set_bio", {"text": VALID_CONTENT})]
    due = await repo.get_occurrence(
        OWNER, task.id, occurrence_key(task.id, boundary),
    )
    assert due.status == "succeeded"
    assert due.result_metadata["model_routing"]["actual_model"] == "gpt-tested"

    # The next boundary was advanced and prepared ahead with its own evidence.
    updated = await repo.get_task(OWNER, task.id)
    assert updated.next_run_at > boundary
    following = await repo.get_occurrence(
        OWNER, task.id, occurrence_key(task.id, updated.next_run_at),
    )
    assert following.status == "claimed"
    assert following.preparation_metadata["kind"] == "prepared_action"
    assert (
        following.result_metadata["model_routing"]["actual_model"] == "gpt-tested"
    )
    assert await scheduler.run_once(boundary + timedelta(seconds=1)) == 0
    assert await repo.next_run_hint(OWNER) == updated.next_run_at
