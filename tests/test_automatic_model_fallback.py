"""Shared Automatic Model Fallback and Recovery.

These tests exercise the real ProviderManager routing path with the existing
Model Testing candidate feed and health tracker:

* selected primary model first, healthy primary never replaced;
* failed primary falls back to AVAILABLE Model Testing models only;
* configurable consecutive-failure threshold quarantines the failing model;
* quarantined models are skipped and recover when the quarantine expires;
* successful execution resets the model's failure streak;
* model-specific and provider-wide failures keep their actual scope;
* exhausted fallback returns one bounded, accurate failure;
* persisted settings apply at runtime;
* a manual route with Automatic Fallback enabled uses the shared tested-model
  pool dynamically without a task-row change, while either the task toggle
  OFF or the global Automatic Fallback setting OFF stays primary-only;
* legacy stored fallback lists are ignored and never restrict the pool.
"""
from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from backend.ai import fallback_settings, model_tester
from backend.ai.providers.base.capabilities import ProviderCapabilities
from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.base.contract import BaseProvider, ProviderResponse
from backend.ai.providers.manager import manager as manager_module
from backend.ai.providers.manager.health import ProviderHealthState
from backend.ai.providers.manager.manager import ProviderManager
from backend.db import client as db_client

MESSAGES = [{"role": "user", "content": "hi"}]


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch):
    fallback_settings.reset_for_tests()
    monkeypatch.setattr(manager_module, "_RETRY_BACKOFF_SECONDS", 0.0)
    yield
    fallback_settings.reset_for_tests()


class _Probe:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def record(self, provider: str, model: str) -> None:
        self.calls.append((provider, model))


class _Provider(BaseProvider):
    def __init__(
        self,
        name: str,
        model: str = "primary",
        *,
        responses: dict[str, list[ProviderResponse]] | None = None,
        probe: _Probe | None = None,
        supports_tools: bool = True,
    ) -> None:
        super().__init__(
            ProviderConfig(provider_name=name, enabled=True, default_model=model)
        )
        self._name = name
        self._responses = {k: list(v) for k, v in (responses or {}).items()}
        self._probe = probe or _Probe()
        self._supports_tools = supports_tools
        self.calls: list[str] = []

    @property
    def name(self) -> str:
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
        self._probe.record(self._name, model)
        queue = self._responses.get(model)
        if queue:
            return queue.pop(0)
        defaults = self._responses.get("*")
        if defaults:
            return defaults.pop(0)
        return ProviderResponse(text="ok", provider_name=self._name, success=True)

    def initialize(self) -> None:
        return None

    def shutdown(self) -> None:
        return None

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    def health(self) -> dict[str, Any]:
        return {"healthy": True}


class _Status:
    def __init__(
        self, name: str, default_model: str = "", has_key: bool = True
    ) -> None:
        self.name = name
        self.default_model = default_model
        self.capability_kind = "chat"
        self.has_key = has_key


def _ok(model: str = "ok") -> ProviderResponse:
    return ProviderResponse(text="ok", provider_name="", success=True)


def _fail(category: str, **meta: Any) -> ProviderResponse:
    payload = {"failure_type": category, **meta}
    return ProviderResponse(text=category, provider_name="", success=False, metadata=payload)


def _model_not_found() -> ProviderResponse:
    return _fail("model_not_found", http_status=404)


def _timeout() -> ProviderResponse:
    return _fail("timeout")


def _manager(*providers: _Provider) -> ProviderManager:
    pm = ProviderManager()
    for provider in providers:
        pm.register_provider(provider)
    if providers:
        pm.switch_provider(providers[0].name)
    pm._fallback_chain = []
    return pm


def _manual(pm: ProviderManager, provider: str, model: str, **overrides: Any) -> dict[str, Any]:
    route = {
        "mode": "manual",
        "provider": provider,
        "model": model,
        "fallback": False,
    }
    route.update(overrides)
    return route


def _task22_route() -> dict[str, Any]:
    return {
        "mode": "manual",
        "provider": "gemini",
        "model": "gemini-3.5-flash",
        "fallback": True,
    }


def _feed(pm: ProviderManager, results: list[dict[str, Any]], providers: list[_Status]) -> None:
    import backend.ai.engine.engine as engine_module
    from types import SimpleNamespace

    with patch.object(engine_module, "get_engine", lambda: SimpleNamespace(provider_manager=pm)):
        model_tester._feed_production_candidates(results, {}, providers)


def _available(provider: str, model: str, **extra: Any) -> dict[str, Any]:
    return {"provider": provider, "model": model, "status": "AVAILABLE", **extra}


# ── Primary priority and automatic fallback ─────────────────────────────────


@pytest.mark.asyncio
async def test_healthy_primary_is_always_tried_first_and_not_replaced():
    probe = _Probe()
    p = _Provider("p", "primary", probe=probe)
    pm = _manager(p)
    _feed(pm, [_available("p", "backup")], [_Status("p", "primary")])

    response = await pm.chat(MESSAGES)

    assert response.success is True
    assert probe.calls == [("p", "primary")]
    assert (response.metadata or {}).get("fallback") is None


@pytest.mark.asyncio
async def test_failed_primary_triggers_automatic_fallback():
    probe = _Probe()
    p = _Provider(
        "p",
        "primary",
        responses={"primary": [_model_not_found()], "backup": [_ok()]},
        probe=probe,
    )
    pm = _manager(p)
    _feed(pm, [_available("p", "backup")], [_Status("p", "primary")])

    response = await pm.chat(MESSAGES)

    assert response.success is True
    assert probe.calls == [("p", "primary"), ("p", "backup")]
    assert response.metadata.get("model_fallback") is True
    assert response.metadata.get("fallback_to_model") == "backup"


@pytest.mark.asyncio
async def test_every_available_model_testing_pair_can_serve_as_fallback():
    probe = _Probe()
    gemini = _Provider(
        "gemini", "primary", responses={"primary": [_model_not_found()]}, probe=probe
    )
    groq = _Provider(
        "groq", "configured", responses={"groq-tested": [_ok()]}, probe=probe
    )
    pm = _manager(gemini, groq)
    _feed(
        pm,
        [_available("groq", "groq-tested")],
        [_Status("gemini", "primary"), _Status("groq", "configured")],
    )

    response = await pm.chat(
        MESSAGES, routing=_manual(pm, "gemini", "primary", fallback=True)
    )

    assert response.success is True
    assert probe.calls == [("gemini", "primary"), ("groq", "groq-tested")]
    assert response.metadata["routing"]["fallback_occurred"] is True


@pytest.mark.asyncio
async def test_untested_and_unsuccessful_models_are_never_selected():
    probe = _Probe()
    p = _Provider("p", "primary", responses={"primary": [_model_not_found()]}, probe=probe)
    pm = _manager(p)
    _feed(
        pm,
        [
            {"provider": "p", "model": "untested", "status": "NOT_TESTED"},
            {"provider": "p", "model": "failed", "status": "PROVIDER_ERROR"},
            {"provider": "p", "model": "cached", "status": "AVAILABLE", "cached": True},
        ],
        [_Status("p", "primary")],
    )

    response = await pm.chat(
        MESSAGES, routing=_manual(pm, "p", "primary", fallback=True)
    )

    assert response.success is False
    assert probe.calls == [("p", "primary")]
    assert pm._model_candidates == {}


# ── Quarantine threshold, skip and recovery ───────────────────────────────────


def _advance_clock(monkeypatch, clock: list[float], value: float) -> None:
    clock[0] = value


@pytest.mark.asyncio
async def test_threshold_quarantines_model_and_other_eligible_models_keep_serving(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(
        "backend.ai.providers.manager.health.time.monotonic", lambda: clock[0]
    )
    probe = _Probe()
    p = _Provider(
        "p",
        "primary",
        responses={
            "primary": [_timeout(), _timeout(), _timeout(), _timeout()],
            "backup": [_ok(), _ok(), _ok()],
        },
        probe=probe,
    )
    pm = _manager(p)
    _feed(pm, [_available("p", "backup")], [_Status("p", "primary")])
    pm.apply_fallback_settings(
        {"enabled": True, "failure_threshold": 2, "quarantine_seconds": 120}
    )

    first = await pm.chat(MESSAGES)
    assert first.success is True
    assert pm._health.model_state("p", "primary") == ProviderHealthState.COOLING_DOWN
    assert pm._health.model_failure_streak("p", "primary") == 1

    _advance_clock(monkeypatch, clock, 1040.0)  # past 30s cooldown, before threshold
    second = await pm.chat(MESSAGES)
    assert second.success is True
    assert pm._health.model_state("p", "primary") == ProviderHealthState.QUARANTINED
    assert pm._health.model_quarantine_remaining("p", "primary") > 0
    assert pm._health.state("p") == ProviderHealthState.HEALTHY

    # While quarantined the primary is skipped completely; the fallback serves.
    probe.calls.clear()
    third = await pm.chat(MESSAGES)
    assert third.success is True
    assert probe.calls == [("p", "backup")]
    assert [call for call in probe.calls if call == ("p", "primary")] == []

    # After quarantine expires, the primary becomes eligible and is first again.
    _advance_clock(monkeypatch, clock, 1200.0)
    p._responses["primary"] = [_ok()]
    probe.calls.clear()
    fourth = await pm.chat(MESSAGES)
    assert fourth.success is True
    assert probe.calls == [("p", "primary")]
    assert pm._health.model_failure_streak("p", "primary") == 0


@pytest.mark.asyncio
async def test_successful_execution_resets_consecutive_failure_counter(monkeypatch):
    clock = [2000.0]
    monkeypatch.setattr(
        "backend.ai.providers.manager.health.time.monotonic", lambda: clock[0]
    )
    p = _Provider(
        "p",
        "primary",
        responses={"primary": [_timeout(), _timeout(), _ok()]},
    )
    pm = _manager(p)
    _feed(pm, [_available("p", "backup")], [_Status("p", "primary")])
    pm.apply_fallback_settings(
        {"enabled": True, "failure_threshold": 3, "quarantine_seconds": 600}
    )

    await pm.chat(MESSAGES)
    assert pm._health.model_failure_streak("p", "primary") == 1

    _advance_clock(monkeypatch, clock, 2100.0)
    second = await pm.chat(MESSAGES)
    assert second.success is True
    assert pm._health.model_failure_streak("p", "primary") == 0
    assert pm._health.is_model_available("p", "primary") is True


@pytest.mark.asyncio
async def test_model_scoped_rate_limit_quarantines_model_not_provider():
    p = _Provider(
        "p",
        "primary",
        responses={
            "primary": [
                _fail(
                    "rate_limited",
                    http_status=429,
                    retry_after=30,
                    rate_limit_scope="model",
                )
                for _ in range(2)
            ],
            "backup": [_ok(), _ok()],
        },
    )
    pm = _manager(p)
    _feed(pm, [_available("p", "backup")], [_Status("p", "primary")])
    pm.apply_fallback_settings(
        {"enabled": True, "failure_threshold": 2, "quarantine_seconds": 300}
    )

    await pm.chat(MESSAGES)
    pm._health.record_model_failure("p", "primary", "rate_limited")
    assert pm._health.model_state("p", "primary") == ProviderHealthState.QUARANTINED
    assert pm._health.state("p") == ProviderHealthState.HEALTHY

    response = await pm.chat(MESSAGES)
    assert response.success is True
    assert p.calls == ["primary", "backup", "backup"]


@pytest.mark.asyncio
async def test_provider_scoped_and_auth_failures_keep_provider_scope():
    quota = _Provider(
        "quota",
        "primary",
        responses={
            "*": [
                _fail(
                    "rate_limited",
                    http_status=429,
                    retry_after=60,
                    provider_error_message="You exceeded your current quota",
                )
            ]
        },
    )
    pm = _manager(quota)
    _feed(pm, [_available("quota", "backup")], [_Status("quota", "primary")])
    response = await pm.chat(MESSAGES)
    assert response.success is False
    assert pm._health.state("quota") == ProviderHealthState.COOLING_DOWN
    assert pm._health.model_state("quota", "primary") == ProviderHealthState.HEALTHY

    auth = _Provider(
        "auth", "primary", responses={"*": [_fail("auth", http_status=401)]}
    )
    pm2 = _manager(auth)
    await pm2.chat(MESSAGES)
    assert pm2._health.state("auth") == ProviderHealthState.DISABLED
    assert pm2._health.model_state("auth", "primary") == ProviderHealthState.HEALTHY


# ── Bounded exhaustion and manual Task #22-style route ───────────────────────


@pytest.mark.asyncio
async def test_fallback_exhaustion_is_bounded_and_accurate():
    probe = _Probe()
    p = _Provider(
        "p",
        "primary",
        responses={
            "primary": [_model_not_found()],
            "backup-1": [_model_not_found()],
            "backup-2": [_model_not_found()],
        },
        probe=probe,
    )
    pm = _manager(p)
    _feed(
        pm,
        [_available("p", "backup-1"), _available("p", "backup-2")],
        [_Status("p", "primary")],
    )

    response = await pm.chat(
        MESSAGES, routing=_manual(pm, "p", "primary", fallback=True)
    )

    assert response.success is False
    assert probe.calls == [("p", "primary"), ("p", "backup-1"), ("p", "backup-2")]
    meta = response.metadata or {}
    assert meta["fallback_exhausted"] is True
    assert meta["reason"] == "provider_request_failed"
    assert len(meta["errors"]) == 3


@pytest.mark.asyncio
async def test_task22_manual_route_with_empty_fallbacks_uses_shared_tested_pool():
    probe = _Probe()
    gemini = _Provider(
        "gemini",
        "default-gemini",
        responses={"gemini-3.5-flash": [_model_not_found()]},
        probe=probe,
    )
    openai = _Provider(
        "openai", "default-openai", responses={"gpt-tested": [_ok()]}, probe=probe
    )
    pm = _manager(gemini, openai)
    _feed(
        pm,
        [_available("openai", "gpt-tested"), _available("gemini", "gemini-tested")],
        [_Status("gemini", "default-gemini"), _Status("openai", "default-openai")],
    )

    response = await pm.chat(MESSAGES, routing=_task22_route())

    assert response.success is True
    assert probe.calls[0] == ("gemini", "gemini-3.5-flash")
    assert probe.calls[1] in [
        ("gemini", "gemini-tested"),
        ("openai", "gpt-tested"),
    ]
    assert response.metadata["routing"]["configured_model"] == "gemini-3.5-flash"
    assert "configured_fallbacks" not in response.metadata["routing"]
    assert "fallback_scope" not in response.metadata["routing"]
    assert response.metadata["routing"]["fallback_occurred"] is True


@pytest.mark.asyncio
async def test_disabled_automatic_fallback_does_not_use_the_shared_pool():
    probe = _Probe()
    p = _Provider(
        "p",
        "primary",
        responses={"primary": [_model_not_found()], "backup": [_ok()]},
        probe=probe,
    )
    pm = _manager(p)
    _feed(pm, [_available("p", "backup")], [_Status("p", "primary")])
    pm.apply_fallback_settings(
        {"enabled": False, "failure_threshold": 5, "quarantine_seconds": 600}
    )

    # Both the task fallback flag and the global setting are off: primary only.
    response = await pm.chat(
        MESSAGES, routing=_manual(pm, "p", "primary", fallback=False)
    )

    assert response.success is False
    assert probe.calls == [("p", "primary")]


@pytest.mark.asyncio
async def test_task_disabled_fallback_is_primary_only_even_with_global_enabled():
    probe = _Probe()
    gemini = _Provider(
        "gemini", "primary", responses={"primary": [_model_not_found()]}, probe=probe
    )
    groq = _Provider(
        "groq", "configured", responses={"groq-tested": [_ok()]}, probe=probe
    )
    pm = _manager(gemini, groq)
    _feed(
        pm,
        [_available("groq", "groq-tested")],
        [_Status("gemini", "primary"), _Status("groq", "configured")],
    )

    # Global Automatic Fallback defaults to ON, but the task's explicit OFF
    # flag must keep the route primary-only.
    assert fallback_settings.current()["enabled"] is True
    response = await pm.chat(
        MESSAGES, routing=_manual(pm, "gemini", "primary", fallback=False)
    )

    assert response.success is False
    assert probe.calls == [("gemini", "primary")]
    assert response.metadata["routing"]["fallback_enabled"] is False


@pytest.mark.asyncio
async def test_shared_pool_is_dynamic_and_never_frozen_into_the_task_route():
    probe = _Probe()
    gemini = _Provider(
        "gemini",
        "primary",
        responses={"gemini-3.5-flash": [_model_not_found(), _model_not_found()]},
        probe=probe,
    )
    groq = _Provider(
        "groq",
        "configured",
        responses={"groq-tested": [_ok()], "groq-new": [_ok()]},
        probe=probe,
    )
    pm = _manager(gemini, groq)
    route = _task22_route()  # canonical toggle-only route

    _feed(
        pm,
        [_available("groq", "groq-tested")],
        [_Status("gemini", "primary"), _Status("groq", "configured")],
    )
    first = await pm.chat(MESSAGES, routing=route)
    assert first.success is True
    assert probe.calls[-1] == ("groq", "groq-tested")

    # The pool is replaced by a newer Model Testing result; the stored task
    # route is unchanged and the next execution follows the new pool.
    _feed(
        pm,
        [_available("groq", "groq-new")],
        [_Status("gemini", "primary"), _Status("groq", "configured")],
    )
    second = await pm.chat(MESSAGES, routing=route)
    assert second.success is True
    assert probe.calls[-1] == ("groq", "groq-new")
    assert "fallbacks" not in route
    assert route["fallback"] is True


@pytest.mark.asyncio
async def test_legacy_fallback_list_is_ignored_when_global_pool_is_off():
    probe = _Probe()
    p = _Provider(
        "p",
        "primary",
        responses={"primary": [_model_not_found()], "legacy": [_ok()]},
        probe=probe,
    )
    pm = _manager(p)
    _feed(pm, [_available("p", "shared")], [_Status("p", "primary")])
    pm.apply_fallback_settings(
        {"enabled": False, "failure_threshold": 5, "quarantine_seconds": 600}
    )
    legacy_route = _manual(
        pm, "p", "primary", fallback=True,
        fallback_scope="same_provider",
        fallbacks=[{"provider": "p", "model": "legacy"}],
    )

    response = await pm.chat(MESSAGES, routing=legacy_route)

    assert response.success is False
    assert probe.calls == [("p", "primary")]
    assert response.metadata["routing"]["fallback_occurred"] is False


@pytest.mark.asyncio
async def test_legacy_fallback_list_is_ignored_when_enabled_and_shared_pool_runs():
    probe = _Probe()
    p = _Provider(
        "p",
        "primary",
        responses={
            "primary": [_model_not_found()],
            "legacy": [_ok()],
            "shared": [_ok()],
        },
        probe=probe,
    )
    pm = _manager(p)
    _feed(pm, [_available("p", "shared")], [_Status("p", "primary")])
    legacy_route = _manual(
        pm, "p", "primary", fallback=True,
        fallback_scope="cross_provider",
        fallbacks=[{"provider": "p", "model": "legacy"}],
    )

    response = await pm.chat(MESSAGES, routing=legacy_route)

    assert response.success is True
    assert probe.calls == [("p", "primary"), ("p", "shared")]
    assert response.metadata["routing"]["fallback_occurred"] is True


# ── Persisted settings and runtime application ───────────────────────────────


class _Store:
    def __init__(self) -> None:
        self.documents: dict[str, str] = {}
        self.fail = False

    async def write(self, key: str, value: str) -> bool:
        if self.fail:
            return False
        self.documents[key] = value
        return True

    async def state(self, key: str) -> tuple[str | None, bool]:
        return self.documents.get(key), True


@pytest.mark.asyncio
async def test_settings_persist_and_apply_at_runtime(monkeypatch):
    store = _Store()
    monkeypatch.setattr(db_client, "settings_document_write", store.write)
    monkeypatch.setattr(db_client, "settings_document_state", store.state)
    from types import SimpleNamespace
    import backend.ai.engine.engine as engine_module

    pm = ProviderManager()
    monkeypatch.setattr(
        engine_module, "get_engine", lambda: SimpleNamespace(provider_manager=pm)
    )

    ok, _ = await fallback_settings.update(
        enabled=False, failure_threshold=3, quarantine_seconds=120
    )
    assert ok is True
    stored = json.loads(store.documents[fallback_settings.DOCUMENT_KEY])
    assert stored["enabled"] is False
    assert stored["failure_threshold"] == 3
    assert stored["quarantine_seconds"] == 120
    assert pm.fallback_settings_snapshot() == {
        "enabled": False,
        "failure_threshold": 3,
        "quarantine_seconds": 120,
    }
    assert pm._health.failure_threshold() == 3
    assert pm._health.quarantine_seconds() == 120.0

    # Invalid input is refused and changes nothing.
    ok, detail = await fallback_settings.update(failure_threshold=0)
    assert ok is False and "threshold" in detail.lower()
    ok, detail = await fallback_settings.update(quarantine_seconds=999999)
    assert ok is False

    # An unpersisted change is reported honestly.
    store.fail = True
    ok, detail = await fallback_settings.update(enabled=True)
    assert ok is False
    assert fallback_settings.current()["enabled"] is False

    # A fresh process loads the persisted policy.
    fallback_settings.reset_for_tests()
    loaded = await fallback_settings.load()
    assert loaded == {"enabled": False, "failure_threshold": 3, "quarantine_seconds": 120}


@pytest.mark.asyncio
async def test_fallback_panel_and_input_validation(monkeypatch):
    from backend.bot.handlers import ai as ai_module
    import backend.helper.client as helper_client
    import backend.helper.inline_engine as inline_engine

    store = _Store()
    monkeypatch.setattr(db_client, "settings_document_write", store.write)
    monkeypatch.setattr(db_client, "settings_document_state", store.state)
    from types import SimpleNamespace
    import backend.ai.engine.engine as engine_module

    pm = ProviderManager()
    monkeypatch.setattr(
        engine_module, "get_engine", lambda: SimpleNamespace(provider_manager=pm)
    )

    title, body, buttons = await ai_module._ai_model_fallback_panel_handler(None, "")
    assert title == "Model Fallback"
    assert "Automatic Fallback · On" in body
    assert "Consecutive Failures Before Quarantine · 5" in body
    assert "Quarantine Duration · 600s (10 min)" in body
    datas = [
        getattr(btn, "data", b"")
        for row in buttons
        for btn in (row if isinstance(row, list) else [row])
    ]
    datas = [d.decode() if isinstance(d, bytes) else d for d in datas]
    assert "action:ai_toggle_auto_fallback" in datas
    assert "input:ai_fallback:failure_threshold" in datas
    assert "input:ai_fallback:quarantine_seconds" in datas

    helper = type("H", (), {"edit_message": AsyncMock()})()
    with patch.object(helper_client, "get_client", return_value=helper), \
         patch.object(inline_engine, "_self_client", None):
        await ai_module._ai_fallback_threshold_input("0", 100, 11, 100, 55)
    assert fallback_settings.current()["failure_threshold"] == 5
    args, _kwargs = helper.edit_message.await_args
    assert "whole number" in args[2] or "Failure threshold" in args[2]

    with patch.object(helper_client, "get_client", return_value=helper), \
         patch.object(inline_engine, "_self_client", None):
        await ai_module._ai_fallback_threshold_input("2", 100, 11, 100, 55)
    assert fallback_settings.current()["failure_threshold"] == 2
    assert pm._health.failure_threshold() == 2
