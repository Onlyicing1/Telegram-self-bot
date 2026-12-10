"""Taskloom model routing: complete catalogs and non-repeating fallback.

The two defects pinned here:

  1. A provider catalog could be INCOMPLETE (a fixed display slice, or a
     paginated discovery that published its first pages as if they were the
     whole list). The selector then offered only part of the provider's
     currently usable models.
  2. One Taskloom occurrence prepares its output in bounded rounds. Each
     round used to call the router from scratch, so the same primary model
     was asked again after it had already failed in that occurrence.

Discovery tests exercise the real ``fetch_models`` contract with a fake HTTP
boundary. Routing tests exercise the real ``ProviderManager`` and the real
``TaskExecutionCoordinator._prepare_calls`` seam — the same path a scheduled
occurrence runs — and assert which (provider, model) pairs were actually
asked.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from backend.ai import model_tester
from backend.ai.discovery import ProviderStatus
from backend.ai.model_discovery import (
    _FALLBACK_CATALOG,
    ModelInfo,
    clear_cache,
    fetch_models,
    get_last_fetch_source,
    get_last_fetch_status,
)
from backend.ai.providers.base.capabilities import ProviderCapabilities
from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.base.contract import BaseProvider, ProviderResponse
from backend.ai.providers.manager import manager as manager_module
from backend.ai.providers.manager.manager import ProviderManager
from backend.ai.task_execution import (
    AIActionPreparator,
    TaskExecutionCoordinator,
    TaskPreparationError,
)

GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta"
TEMPLATES = [{"name": "send_message", "arguments": {"text": ""}}]
INSTRUCTION = "Write a short friendly greeting."


# ── HTTP / provider doubles ────────────────────────────────────────────────


def _resp(status_code: int, payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    return resp


def _client(*responses) -> AsyncMock:
    client = AsyncMock()
    if len(responses) == 1:
        only = responses[0]

        async def _get(*_args, **_kwargs):
            return only

        client.get = AsyncMock(side_effect=_get)
    else:
        client.get = AsyncMock(side_effect=list(responses))
    client.__aenter__.return_value = client
    client.__aexit__.return_value = False
    return client


def _generate(name: str, **extra: Any) -> dict:
    return {
        "name": f"models/{name}",
        "supportedGenerationMethods": ["generateContent"],
        **extra,
    }


def _status(provider: str, default_model: str) -> ProviderStatus:
    return ProviderStatus(
        name=provider,
        display_name=provider.title(),
        env_var=f"AI_{provider.upper()}_API_KEY",
        status="available",
        has_key=True,
        validated=True,
        default_model=default_model,
        base_url=GEMINI_BASE if provider == "gemini" else "https://example.test/v1",
        icon="◇",
    )


class _ScriptedProvider(BaseProvider):
    """A real BaseProvider that records the model each request asked for."""

    def __init__(
        self,
        name: str = "p",
        model: str = "primary",
        responses: list[ProviderResponse] | None = None,
    ) -> None:
        super().__init__(
            ProviderConfig(provider_name=name, enabled=True, default_model=model)
        )
        self._name = name
        self._responses = list(responses or [])
        self.calls: list[str] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_tools=True, supports_function_call=True, supports_json=True,
        )

    async def chat(self, messages, **kwargs: Any) -> ProviderResponse:
        model = str(kwargs.get("model") or self._config.default_model or "")
        self.calls.append(model)
        if self._responses:
            return self._responses.pop(0)
        return ProviderResponse(text="ok", provider_name=self._name, success=True)

    def initialize(self) -> None:
        return None

    def shutdown(self) -> None:
        return None

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    def health(self) -> dict[str, Any]:
        return {"healthy": True}


def _ok(text: str, provider: str = "p") -> ProviderResponse:
    return ProviderResponse(text=text, provider_name=provider, success=True)


def _failed(
    provider: str = "p", status: int = 404, failure_type: str = "model_not_found",
) -> ProviderResponse:
    return ProviderResponse(
        text="model not found",
        provider_name=provider,
        success=False,
        metadata={"http_status": status, "failure_type": failure_type},
    )


def _actions_payload(text: str = "hello") -> str:
    return json.dumps({
        "actions": [{"name": "send_message", "arguments": {"text": text}}],
    })


def _manager(provider: _ScriptedProvider) -> ProviderManager:
    pm = ProviderManager()
    pm.register_provider(provider)
    pm.switch_provider(provider.name)
    pm._fallback_chain = []
    return pm


def _coordinator(pm: ProviderManager) -> TaskExecutionCoordinator:
    return TaskExecutionCoordinator(
        repository=MagicMock(),
        executor=MagicMock(),
        owner_id=1,
        context=MagicMock(),
        preparator=AIActionPreparator(pm),
    )


# ── 1. Gemini discovery: every page, every eligible model ──────────────────


@pytest.mark.asyncio
async def test_gemini_pagination_publishes_every_eligible_model():
    clear_cache("gemini")
    pages = [
        {
            "models": [_generate("gemini-2.5-flash"), _generate("gemini-2.5-pro")],
            "nextPageToken": "page-2",
        },
        {
            "models": [
                _generate("gemini-3-flash-preview"),
                _generate("gemini-3-pro-preview"),
                # Image generation is not a chat target and must stay out.
                _generate("gemini-2.5-flash-image"),
            ],
            "nextPageToken": "page-3",
        },
        {
            "models": [
                _generate("gemini-2.5-flash-lite"),
                {"name": "models/text-embedding-004",
                 "supportedGenerationMethods": ["embedContent"]},
            ],
        },
    ]
    client = _client(*[_resp(200, page) for page in pages])

    with patch("backend.ai.model_discovery.httpx.AsyncClient", return_value=client):
        models = await fetch_models("gemini", "fake-key", GEMINI_BASE)

    ids = [m.id for m in models]
    assert ids == [
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
        "gemini-2.5-pro",
        "gemini-3-flash-preview",
        "gemini-3-pro-preview",
    ]
    assert "gemini-2.5-flash-image" not in ids
    assert "text-embedding-004" not in ids
    assert client.get.call_count == 3
    assert all(c.kwargs["params"]["pageSize"] == 100 for c in client.get.call_args_list)
    assert [c.kwargs["params"].get("pageToken") for c in client.get.call_args_list] == [
        None, "page-2", "page-3",
    ]
    assert get_last_fetch_source("gemini") == "api"
    assert get_last_fetch_status("gemini") == "ok"


@pytest.mark.asyncio
async def test_a_later_page_failure_never_publishes_a_partial_catalog():
    clear_cache("gemini")
    page_one = {
        "models": [_generate("gemini-2.5-flash"), _generate("gemini-3-pro-preview")],
        "nextPageToken": "page-2",
    }
    client = _client(_resp(200, page_one), _resp(500, {}))

    with patch("backend.ai.model_discovery.httpx.AsyncClient", return_value=client):
        models = await fetch_models("gemini", "fake-key", GEMINI_BASE)

    # The first page is NOT the catalog. Publishing it would hide every model
    # on the failed page; the curated list is the honest degraded answer.
    assert [m.id for m in models] == _FALLBACK_CATALOG["gemini"]
    assert get_last_fetch_source("gemini") == "fallback"
    assert get_last_fetch_status("gemini") == "incomplete"


@pytest.mark.asyncio
async def test_unfinished_pagination_at_the_bound_is_never_complete():
    clear_cache("gemini")
    page = {
        "models": [_generate("gemini-2.5-flash")],
        "nextPageToken": "never-ends",
    }
    client = _client(_resp(200, page))

    with patch("backend.ai.model_discovery.httpx.AsyncClient", return_value=client):
        models = await fetch_models("gemini", "fake-key", GEMINI_BASE)

    assert client.get.call_count == 10
    assert [m.id for m in models] == _FALLBACK_CATALOG["gemini"]
    assert get_last_fetch_status("gemini") == "incomplete"


@pytest.mark.asyncio
async def test_empty_and_failed_discovery_are_distinguishable():
    clear_cache("gemini")
    empty = _client(_resp(200, {"models": [
        {"name": "models/text-embedding-004",
         "supportedGenerationMethods": ["embedContent"]},
    ]}))
    with patch("backend.ai.model_discovery.httpx.AsyncClient", return_value=empty):
        empty_models = await fetch_models("gemini", "fake-key", GEMINI_BASE)
    assert [m.id for m in empty_models] == _FALLBACK_CATALOG["gemini"]
    assert get_last_fetch_status("gemini") == "empty"
    assert get_last_fetch_source("gemini") == "fallback"

    clear_cache("gemini")
    failing = _client(_resp(403, {}))
    with patch("backend.ai.model_discovery.httpx.AsyncClient", return_value=failing):
        failed_models = await fetch_models("gemini", "fake-key", GEMINI_BASE)
    assert [m.id for m in failed_models] == _FALLBACK_CATALOG["gemini"]
    assert get_last_fetch_status("gemini") == "error"
    assert get_last_fetch_source("gemini") == "fallback"


def test_web_catalog_returns_every_discovered_model(monkeypatch):
    """A display slice in the catalog endpoint silently hides models."""
    monkeypatch.setattr("backend.web.app._optional_off", lambda key: False)
    from backend.web.app import app

    catalog = [
        ModelInfo(id=f"gemini-3-{index:02d}", name=f"gemini-3-{index:02d}", provider="gemini")
        for index in range(40)
    ]

    async def fake_fetch(*_args, **_kwargs):
        return list(catalog)

    with patch(
        "backend.ai.discovery.discover_providers",
        new_callable=AsyncMock,
        return_value=[_status("gemini", "gemini-2.5-flash")],
    ), patch("backend.ai.model_discovery.fetch_models", side_effect=fake_fetch):
        response = TestClient(app).get("/api/ai/models")

    assert response.status_code == 200
    models = response.json()["providers"][0]["models"]
    assert [m["id"] for m in models] == [m.id for m in catalog]


@pytest.mark.asyncio
async def test_taskloom_pool_receives_every_proven_model(monkeypatch):
    """The complete validated catalog feeds the production candidate pool."""
    monkeypatch.setattr(manager_module, "_RETRY_BACKOFF_SECONDS", 0.0)
    catalog = [ModelInfo(
        id="gemini-2.5-flash", name="gemini-2.5-flash", provider="gemini",
    )] + [
        ModelInfo(id=f"gemini-3-{index:02d}", name=f"gemini-3-{index:02d}", provider="gemini")
        for index in range(40)
    ]
    pm = _manager(_ScriptedProvider("gemini", "gemini-2.5-flash"))

    async def fake_fetch(*_args, **_kwargs):
        return list(catalog)

    async def fake_test(provider, display, icon, model, timeout=8.0):
        return {
            "provider": provider, "display_name": display, "icon": icon,
            "model": model, "status": "AVAILABLE", "error": None,
            "latency_s": 0.1, "http_status": 200, "retry_after": None,
            "error_type": None, "provider_code": None, "finish_reason": None,
            "capabilities": [],
        }

    with patch(
        "backend.ai.model_tester.discover_providers",
        new_callable=AsyncMock,
        return_value=[_status("gemini", "gemini-2.5-flash")],
    ), patch("backend.ai.model_tester._get_env", return_value="fake-key"), \
         patch("backend.ai.model_tester.fetch_models", side_effect=fake_fetch), \
         patch("backend.ai.model_tester.get_last_fetch_source", return_value="api"), \
         patch("backend.ai.model_tester.test_single_model", side_effect=fake_test), \
         patch("backend.ai.candidate_pool.publish", new_callable=AsyncMock, return_value=True), \
         patch(
             "backend.ai.engine.engine.get_engine",
             return_value=SimpleNamespace(provider_manager=pm),
         ):
        payload = await model_tester.test_all_models(owner_id=0)

    candidates = pm._model_candidates["gemini"]
    assert len(payload["results"]) == 41
    assert candidates == [f"gemini-3-{index:02d}" for index in range(40)]
    assert "gemini-2.5-flash" not in candidates  # the router tries it first


# ── 2. Fallback progression within ONE Taskloom occurrence ─────────────────


@pytest.mark.asyncio
async def test_a_failed_primary_is_not_retried_in_the_same_occurrence(monkeypatch):
    monkeypatch.setattr(manager_module, "_RETRY_BACKOFF_SECONDS", 0.0)
    provider = _ScriptedProvider(responses=[_ok("not json"), _ok(_actions_payload())])
    pm = _manager(provider)
    pm.set_model_candidates("p", ["m1"])
    attempted: list[dict[str, Any]] = []

    prepared, _evidence = await _coordinator(pm)._prepare_calls(
        TEMPLATES, INSTRUCTION, attempted_candidates=attempted,
    )

    assert provider.calls == ["primary", "m1"]
    assert prepared == [
        {"name": "send_message", "arguments": {"text": "hello"}},
    ]
    # The caller-owned log is the record the occurrence persists.
    assert [(entry["provider"], entry["model"]) for entry in attempted] == [
        ("p", "primary"), ("p", "m1"),
    ]
    assert [entry["outcome"] for entry in attempted] == ["invalid_json", "success"]


@pytest.mark.asyncio
async def test_consecutive_failures_advance_through_distinct_candidates(monkeypatch):
    monkeypatch.setattr(manager_module, "_RETRY_BACKOFF_SECONDS", 0.0)
    provider = _ScriptedProvider(
        responses=[_ok("not json"), _ok("still not json"), _ok(_actions_payload())]
    )
    pm = _manager(provider)
    pm.set_model_candidates("p", ["m1", "m2"])

    prepared, _evidence = await _coordinator(pm)._prepare_calls(TEMPLATES, INSTRUCTION)

    assert provider.calls == ["primary", "m1", "m2"]
    assert prepared[0]["arguments"] == {"text": "hello"}


@pytest.mark.asyncio
async def test_exhaustion_reports_the_exact_attempt_order(monkeypatch):
    monkeypatch.setattr(manager_module, "_RETRY_BACKOFF_SECONDS", 0.0)
    provider = _ScriptedProvider(responses=[_ok("not json"), _ok("still not json")])
    pm = _manager(provider)
    pm.set_model_candidates("p", ["m1"])

    with pytest.raises(TaskPreparationError) as caught:
        await _coordinator(pm)._prepare_calls(TEMPLATES, INSTRUCTION)

    error = caught.value
    assert provider.calls == ["primary", "m1"]  # never a third ask of either
    assert error.category == "provider_failure"
    assert [entry["provider"] for entry in error.provider_attempts] == ["p", "p"]
    assert [entry["model"] for entry in error.provider_attempts] == ["primary", "m1"]
    assert [entry["outcome"] for entry in error.provider_attempts] == [
        "invalid_json", "invalid_json",
    ]


@pytest.mark.asyncio
async def test_fallback_off_attempts_only_the_primary(monkeypatch):
    monkeypatch.setattr(manager_module, "_RETRY_BACKOFF_SECONDS", 0.0)
    provider = _ScriptedProvider(responses=[_ok("not json")] * 6)
    pm = _manager(provider)  # one eligible pair: no fallback candidate exists

    with pytest.raises(TaskPreparationError) as caught:
        await _coordinator(pm)._prepare_calls(TEMPLATES, INSTRUCTION)

    assert provider.calls == ["primary"]
    assert caught.value.category == "provider_failure"
    assert [entry["model"] for entry in caught.value.provider_attempts] == ["primary"]


@pytest.mark.asyncio
async def test_a_new_occurrence_may_use_the_primary_again(monkeypatch):
    monkeypatch.setattr(manager_module, "_RETRY_BACKOFF_SECONDS", 0.0)
    provider = _ScriptedProvider(
        responses=[
            _ok("not json"), _ok(_actions_payload()),
            _ok("not json"), _ok(_actions_payload()),
        ]
    )
    pm = _manager(provider)
    pm.set_model_candidates("p", ["m1"])
    coordinator = _coordinator(pm)

    first, _evidence = await coordinator._prepare_calls(TEMPLATES, INSTRUCTION)
    second, _evidence = await coordinator._prepare_calls(TEMPLATES, INSTRUCTION)

    assert first == second
    assert provider.calls == ["primary", "m1", "primary", "m1"]


@pytest.mark.asyncio
async def test_model_cooldown_still_applies_to_the_next_occurrence(monkeypatch):
    monkeypatch.setattr(manager_module, "_RETRY_BACKOFF_SECONDS", 0.0)
    provider = _ScriptedProvider(
        responses=[_failed(), _ok(_actions_payload()), _ok(_actions_payload())]
    )
    pm = _manager(provider)
    pm.set_model_candidates("p", ["m1"])
    coordinator = _coordinator(pm)

    await coordinator._prepare_calls(TEMPLATES, INSTRUCTION)
    await coordinator._prepare_calls(TEMPLATES, INSTRUCTION)

    # The 404 marked ONLY (p, primary) unavailable; the next occurrence starts
    # again but the existing cooldown sends it straight to the proven sibling.
    assert provider.calls == ["primary", "m1", "m1"]


@pytest.mark.asyncio
async def test_cross_provider_fallback_records_order_and_primary(monkeypatch):
    monkeypatch.setattr(manager_module, "_RETRY_BACKOFF_SECONDS", 0.0)
    primary = _ScriptedProvider(
        "p", "primary", responses=[_failed()] * 2,
    )
    backup = _ScriptedProvider("q", "q1", responses=[_ok("hello", provider="q")])
    pm = ProviderManager()
    pm.register_provider(primary)
    pm.register_provider(backup)
    pm.switch_provider("p")
    pm._fallback_chain = ["q"]
    pm.set_model_candidates("p", ["m1"])

    response = await pm.chat([{"role": "user", "content": "hi"}])

    assert response.success is True
    assert response.provider_name == "q"
    assert primary.calls == ["primary", "m1"]
    assert backup.calls == ["q1"]
    meta = response.metadata or {}
    assert [(entry["provider"], entry["model"]) for entry in meta["attempted_candidates"]] == [
        ("p", "primary"), ("p", "m1"), ("q", "q1"),
    ]
    assert meta["configured_primary_provider"] == "p"
    assert meta["configured_primary_model"] == "primary"
    assert meta["fallback"] is True
    assert meta["fallback_from"] == "p"
    assert meta["fallback_to"] == "q"


@pytest.mark.asyncio
async def test_an_attempted_pair_is_excluded_and_reported(monkeypatch):
    monkeypatch.setattr(manager_module, "_RETRY_BACKOFF_SECONDS", 0.0)
    provider = _ScriptedProvider(responses=[_ok("hello")])
    pm = _manager(provider)
    pm.set_model_candidates("p", ["m1"])

    response = await pm.chat(
        [{"role": "user", "content": "hi"}],
        attempted_candidates=[{"provider": "p", "model": "primary"}],
    )

    assert provider.calls == ["m1"]
    assert response.success is True
    skipped = [
        entry for entry in response.metadata["provider_matrix"]
        if entry.get("reason") == "attempted_in_this_execution"
    ]
    assert [entry["model"] for entry in skipped] == ["primary"]


@pytest.mark.asyncio
async def test_manual_routing_does_not_repeat_a_failed_primary_in_the_next_round(monkeypatch):
    """Per-task routing obeys the same execution-scoped exclusions.

    A task that named its primary and one fallback still regenerates invalid
    output in bounded rounds; the configured primary must not be asked twice
    in that occurrence merely because a new round started.
    """
    monkeypatch.setattr(manager_module, "_RETRY_BACKOFF_SECONDS", 0.0)
    provider = _ScriptedProvider(
        "openai", "gpt-4o-mini",
        responses=[_ok("not json"), _ok(_actions_payload())],
    )
    pm = _manager(provider)
    routing = {
        "mode": "manual",
        "provider": "openai",
        "model": "gpt-4o-mini",
        "fallback": True,
        "fallback_scope": "same_provider",
        "fallbacks": [{"provider": "openai", "model": "gpt-4o"}],
    }
    attempted: list[dict[str, Any]] = []

    prepared, evidence = await _coordinator(pm)._prepare_calls(
        TEMPLATES, INSTRUCTION,
        attempted_candidates=attempted,
        routing=routing,
    )

    assert provider.calls == ["gpt-4o-mini", "gpt-4o"]
    assert prepared == [
        {"name": "send_message", "arguments": {"text": "hello"}},
    ]
    assert [entry["outcome"] for entry in attempted] == ["invalid_json", "success"]
    assert evidence["configured_model"] == "gpt-4o-mini"
    assert (evidence["actual_provider"], evidence["actual_model"]) == (
        "openai", "gpt-4o",
    )
    assert evidence["fallback_occurred"] is True
