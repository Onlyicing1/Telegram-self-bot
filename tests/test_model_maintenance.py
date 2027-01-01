"""Manual/automatic Model Maintenance regressions.

Covers provider update, model refresh, Model Testing and the combined workflow,
all schedule modes, edit/disable, restart persistence, overlap/dedup/catch-up
prevention, provider isolation, cooldown/quota/auth recovery, catalog change
detection, runtime candidate-pool updates and the settings UI contract.
"""
from __future__ import annotations

import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone

import httpx
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from backend.ai import discovery, model_discovery, model_maintenance as mm, model_tester
from backend.ai.database.task_repository import InMemoryTaskRepository
from backend.ai.discovery import ProviderStatus
from backend.ai.model_discovery import ModelInfo
from backend.ai.providers.base.capabilities import ProviderCapabilities
from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.base.contract import BaseProvider, ProviderResponse
from backend.ai.providers.manager.manager import ProviderManager
from backend.ai.task_scheduler import TaskScheduler
from backend.db import client as db_client

ISO = lambda dt: dt.astimezone(timezone.utc).isoformat()


class _Store:
    def __init__(self) -> None:
        self.documents: dict[str, str] = {}
        self.writes: list[tuple[str, str]] = []
        self.readable = True
        self.fail_write = False
        self.fail_keys: set[str] = set()
        self.unreadable_keys: set[str] = set()

    async def state(self, key: str) -> tuple[str | None, bool]:
        if not self.readable or key in self.unreadable_keys:
            return None, False
        return self.documents.get(key), True

    async def write(self, key: str, value: str) -> bool:
        self.writes.append((key, value))
        if self.fail_write or key in self.fail_keys:
            return False
        self.documents[key] = value
        return True


@pytest.fixture(autouse=True)
def env(monkeypatch):
    store = _Store()
    clock = {"now": datetime(2026, 1, 3, 12, 0, tzinfo=timezone.utc)}  # Saturday
    monkeypatch.setattr(db_client, "settings_document_state", store.state)
    monkeypatch.setattr(db_client, "settings_document_write", store.write)
    monkeypatch.setattr(mm, "_now", lambda: clock["now"])
    from backend.ai.providers.manager import health as health_module

    monkeypatch.setattr(
        health_module, "time", SimpleNamespace(monotonic=lambda: clock["now"].timestamp()),
    )
    mm.reset_for_tests()
    yield store, clock
    mm.reset_for_tests()


def _status(
    name: str,
    *,
    has_key: bool = True,
    status: str = "available",
    validated: bool = True,
) -> ProviderStatus:
    return ProviderStatus(
        name=name,
        display_name=name.title(),
        env_var=f"{name.upper()}_API_KEY",
        status=status,
        has_key=has_key,
        validated=validated,
        default_model="",
        base_url="https://api.example.invalid",
        icon="◇",
        capability_kind="chat",
    )


def _models(provider: str, ids: list[str], meta: dict[str, dict[str, Any]] | None = None) -> list[ModelInfo]:
    out = []
    for model_id in ids:
        extra = (meta or {}).get(model_id, {})
        out.append(ModelInfo(
            id=model_id,
            name=extra.get("name", model_id),
            provider=provider,
            context_length=int(extra.get("context_length", 0)),
            capabilities=list(extra.get("capabilities", [])),
            is_free=bool(extra.get("is_free", False)),
        ))
    return out


def _setup_discovery(
    monkeypatch,
    statuses: list[ProviderStatus],
    *,
    fetch_plans: dict[str, list[tuple[str, list[ModelInfo], dict | None]]] | None = None,
    probe_plans: dict[str, list[ProviderStatus | Exception]] | None = None,
):
    monkeypatch.setattr(discovery, "scan_provider_configs", lambda: list(statuses))
    keyed = {s.name for s in statuses if s.has_key}
    monkeypatch.setattr(
        model_discovery,
        "get_api_key_for_provider",
        lambda name: "secret-key" if name in keyed else "",
    )
    monkeypatch.setattr(
        model_discovery, "get_base_url_for_provider", lambda name: "https://api.example.invalid",
    )
    calls = {"fetch": [], "probe": []}
    if fetch_plans is not None:
        plans = {k: list(v) for k, v in fetch_plans.items()}
        state = {"status": {}, "error": {}}

        async def fake_fetch(name, api_key, base_url, force_refresh=False):
            calls["fetch"].append(name)
            queue = plans.get(name)
            if not queue:
                raise AssertionError(f"unexpected fetch_models for {name}")
            step = queue.pop(0) if len(queue) > 1 else queue[0]
            fetch_status, models, error = step
            state["status"][name] = fetch_status
            state["error"][name] = error or {"http_status": None, "retry_after": None}
            return list(models)

        monkeypatch.setattr(model_discovery, "fetch_models", fake_fetch)
        monkeypatch.setattr(
            model_discovery, "get_last_fetch_status", lambda name: state["status"].get(name, ""),
        )
        monkeypatch.setattr(
            model_discovery, "get_last_fetch_error", lambda name: state["error"].get(name, {}),
        )
    if probe_plans is not None:
        pplans = {k: list(v) for k, v in probe_plans.items()}

        async def fake_probe(name):
            calls["probe"].append(name)
            queue = pplans.get(name)
            if not queue:
                raise AssertionError(f"unexpected probe_provider for {name}")
            step = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(step, Exception):
                raise step
            return step

        monkeypatch.setattr(discovery, "probe_provider", fake_probe)
    return calls


def _install_fake_tester(monkeypatch, plan: dict[tuple[str, str], Any]):
    calls: list[tuple[str, str]] = []

    async def fake_test(provider, display_name, icon, model, timeout=8.0):
        calls.append((provider, model))
        spec = plan.get((provider, model), "AVAILABLE")
        if callable(spec):
            spec = spec(provider, model)
        if isinstance(spec, str):
            spec = {"status": spec}
        result = {"provider": provider, "model": model, "status": "AVAILABLE"}
        result.update(spec)
        if result.get("status") == "RATE_LIMITED" and "rate_limit_scope" not in result:
            result["rate_limit_scope"] = "model"
        return result

    monkeypatch.setattr(model_tester, "test_single_model", fake_test)
    return calls


class _StubProvider(BaseProvider):
    def __init__(self, name: str, *, enabled: bool = True, default_model: str = "primary"):
        config = ProviderConfig(provider_name=name, enabled=enabled, default_model=default_model)
        super().__init__(config)
        self._name = name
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
        self.calls.append(str(kwargs.get("model") or ""))
        return ProviderResponse(text="ok", provider_name=self._name, success=True)

    def initialize(self) -> None:
        return None

    def shutdown(self) -> None:
        return None

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    def health(self) -> dict[str, Any]:
        return {"healthy": True}


def _manager(monkeypatch, *providers: tuple[str, dict[str, Any]]) -> ProviderManager:
    pm = ProviderManager()
    for name, kwargs in providers:
        pm.register_provider(_StubProvider(name, **kwargs))
    if providers:
        pm.switch_provider(providers[0][0])
    monkeypatch.setattr(mm, "_pm", lambda: pm)
    monkeypatch.setattr(
        "backend.ai.engine.engine.get_engine", lambda: SimpleNamespace(provider_manager=pm),
    )
    return pm


def _button_data(buttons) -> tuple[list[str], str]:
    data: list[str] = []
    labels: list[str] = []
    for row in buttons:
        for button in (row if isinstance(row, list) else [row]):
            if isinstance(button, (tuple, list)) and len(button) == 2:
                label, raw = button
            else:
                raw = getattr(button, "data", button)
                label = getattr(button, "text", "")
            data.append(raw.decode("utf-8") if isinstance(raw, bytes) else str(raw))
            labels.append(str(label))
    return data, " ".join(labels)


async def _force_due(service, *jobs: str) -> None:
    async with service._lock:
        for job in jobs:
            service._state["jobs"][job]["enabled"] = True
            service._state["jobs"][job]["next_execution_at"] = ISO(mm._now())


# ── manual actions ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_manual_provider_update_checks_configured_providers_and_isolates_auth(env, monkeypatch):
    store, _clock = env
    statuses = [_status("openrouter"), _status("groq"), _status("cohere", has_key=False)]
    calls = _setup_discovery(
        monkeypatch,
        statuses,
        probe_plans={
            "openrouter": [_status("openrouter")],
            "groq": [_status("groq", status="invalid", validated=False)],
        },
    )
    store.documents["ai_config"] = '{"provider":"openrouter","model":"model-a"}'
    store.documents["ai_fallback"] = '{"enabled":true,"threshold":5}'
    service = mm.get_service()
    result = await service.run_manual("provider_update")

    assert result["ok"] is True
    assert result["manual"] is True
    assert result["partial"] is True
    assert set(calls["probe"]) == {"openrouter", "groq"}  # cohere had no key
    by_name = {p["provider"]: p for p in result["providers"]}
    assert by_name["openrouter"]["status"] == "available"
    assert by_name["groq"]["status"] == "invalid"
    assert by_name["cohere"]["status"] == "not_configured"
    assert len(result["auth_failures"]) == 1
    assert service.snapshot()["provider_blocks"]["groq"]["kind"] == "auth"
    assert service.snapshot()["jobs"]["provider_update"]["last_result"]["manual"] is True
    # User configuration and credentials are untouched; no secret in the doc.
    assert store.documents["ai_config"] == '{"provider":"openrouter","model":"model-a"}'
    assert store.documents["ai_fallback"] == '{"enabled":true,"threshold":5}'
    assert "secret-key" not in store.documents[mm.DOCUMENT_KEY]
    assert all(key not in {"ai_config", "ai_fallback"} for key, _ in store.writes)


@pytest.mark.asyncio
async def test_manual_model_refresh_detects_added_removed_returned_and_metadata(env, monkeypatch):
    store, _clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a", "model-b"]), None),
                ("ok", _models("openrouter", ["model-b"]), None),
                (
                    "ok",
                    _models(
                        "openrouter",
                        ["model-b", "model-a", "model-c"],
                        meta={"model-b": {"name": "Model B v2", "context_length": 128000}},
                    ),
                    None,
                ),
            ],
        },
    )
    store.documents["ai_config"] = '{"provider":"openrouter","model":"model-a"}'
    service = mm.get_service()

    first = await service.run_manual("model_refresh")
    assert first["summary"]["added"] == 2
    assert first["summary"]["removed"] == 0
    assert first["summary"]["returned"] == 0

    second = await service.run_manual("model_refresh")
    assert second["removed"] == ["openrouter:model-a"]
    assert second["summary"]["removed"] == 1
    assert service.snapshot()["catalogs"]["openrouter"]["models"] == ["model-b"]

    third = await service.run_manual("model_refresh")
    assert third["added"] == ["openrouter:model-c"]
    assert third["returned"] == ["openrouter:model-a"]
    assert third["metadata_changed"] == ["openrouter:model-b"]
    assert third["summary"] == {
        "providers_checked": 1,
        "providers_skipped": 0,
        "providers_failed": 0,
        "discovered": 3,
        "added": 1,
        "removed": 0,
        "returned": 1,
        "metadata_changed": 1,
    }
    assert service.snapshot()["catalogs"]["openrouter"]["models"] == [
        "model-b", "model-a", "model-c",
    ]
    assert store.documents["ai_config"] == '{"provider":"openrouter","model":"model-a"}'
    assert all(key != "ai_config" for key, _ in store.writes)


@pytest.mark.asyncio
async def test_discovery_failure_preserves_last_known_good_and_recovers_after_wait(env, monkeypatch):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        probe_plans={"openrouter": [_status("openrouter")]},
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a", "model-b"]), None),
                ("error", [], {"http_status": 429, "retry_after": 180}),
                ("ok", _models("openrouter", ["model-a", "model-b", "model-c"]), None),
            ],
        },
    )
    service = mm.get_service()
    await service.run_manual("model_refresh")

    failed = await service.run_manual("model_refresh")
    assert failed["partial"] is True
    assert failed["summary"]["providers_failed"] == 1
    assert failed["summary"]["removed"] == 0
    assert failed["summary"]["added"] == 0
    entry = failed["providers"][0]
    assert entry["preserved_last_known_good"] is True
    assert entry["error_class"] == "rate_limited"
    assert entry["reason"] == "rate_limited"
    assert entry["http_status"] == 429
    assert entry["retry_after"] == 180
    assert service.snapshot()["catalogs"]["openrouter"]["models"] == ["model-a", "model-b"]
    waiting = service.waiting_snapshot()
    assert waiting and waiting[0]["provider"] == "openrouter"
    assert waiting[0]["model"] == "*"
    assert waiting[0]["reason"] == "rate_limited"
    assert waiting[0]["until"] == ISO(clock["now"] + timedelta(minutes=10))

    # During cooldown the provider is skipped, not called, and its LKG stays.
    skipped = await service.run_manual("model_refresh")
    assert skipped["providers"][0]["status"] == "skipped"
    assert skipped["providers"][0]["reason"] == "rate_limited"
    assert skipped["summary"]["providers_failed"] == 0
    assert skipped["summary"]["providers_skipped"] == 1
    assert service.snapshot()["catalogs"]["openrouter"]["models"] == ["model-a", "model-b"]

    clock["now"] += timedelta(minutes=10, seconds=1)
    # A verified probe alone keeps the failure streak until the refresh proves
    # the catalog endpoint recovered too.
    probed = await service.run_manual("provider_update")
    assert probed["providers"][0]["validated"] is True
    block = service.snapshot()["provider_blocks"]["openrouter"]
    assert block["rate_limit_streak"] == 1
    assert block.get("probe_verified_at")
    recovered = await service.run_manual("model_refresh")
    assert recovered["providers"][0]["recovered"] is True
    assert recovered["providers"][0]["recovery_status"] == "recovered"
    assert recovered["recovered"] == ["openrouter"]
    assert "openrouter" not in service.snapshot()["provider_blocks"]
    assert service.waiting_snapshot() == []
    assert service.snapshot()["catalogs"]["openrouter"]["models"] == [
        "model-a", "model-b", "model-c",
    ]


@pytest.mark.asyncio
async def test_provider_failure_isolation_keeps_other_provider_results(env, monkeypatch):
    _store, _clock = env
    statuses = [_status("openrouter"), _status("groq")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [("error", [], {"http_status": 503, "retry_after": None})],
            "groq": [("ok", _models("groq", ["llama-a"]), None)],
        },
    )
    service = mm.get_service()
    result = await service.run_manual("model_refresh")
    by_name = {p["provider"]: p for p in result["providers"]}
    assert by_name["openrouter"]["ok"] is False
    assert by_name["groq"]["ok"] is True
    assert by_name["groq"]["discovered"] == 1
    assert result["partial"] is True
    assert "openrouter" in service.snapshot()["provider_blocks"]
    assert service.snapshot()["catalogs"]["groq"]["models"] == ["llama-a"]
    assert "openrouter" not in service.snapshot()["catalogs"]


# ── scheduling modes, editing, disabling, persistence ───────────────────────

@pytest.mark.asyncio
async def test_all_schedule_modes_and_editing_without_restart(env):
    _store, clock = env
    service = mm.get_service()
    await service.ensure_loaded()
    now = clock["now"]

    ok, _ = await service.update_job(
        "model_refresh", enabled=True,
        schedule={"kind": "minutes", "every": 30, "timezone": "UTC"},
    )
    assert ok
    job = service.snapshot()["jobs"]["model_refresh"]
    assert job["enabled"] is True
    assert mm.format_schedule(job["schedule"]) == "Every 30 minutes (UTC)"
    assert job["next_execution_at"] == ISO(now + timedelta(minutes=30))

    ok, _ = await service.update_job(
        "model_refresh", schedule={"kind": "hours", "every": 6, "timezone": "UTC"},
    )
    assert ok
    job = service.snapshot()["jobs"]["model_refresh"]
    assert mm.format_schedule(job["schedule"]) == "Every 6 hours (UTC)"
    assert job["next_execution_at"] == ISO(now + timedelta(hours=6))

    ok, _ = await service.update_job(
        "model_refresh", schedule={"kind": "daily", "hour": 3, "minute": 0, "timezone": "UTC"},
    )
    assert ok
    job = service.snapshot()["jobs"]["model_refresh"]
    assert mm.format_schedule(job["schedule"]) == "Daily at 03:00 (UTC)"
    # Saturday 12:00 UTC -> Sunday 03:00 UTC (daily schedule picks next day).
    assert job["next_execution_at"] == ISO(datetime(2026, 1, 4, 3, 0, tzinfo=timezone.utc))

    ok, _ = await service.update_job(
        "model_refresh", enabled=False,
        schedule={"kind": "weekly", "weekdays": [1, 5], "hour": 4, "minute": 30, "timezone": "UTC"},
    )
    assert ok
    job = service.snapshot()["jobs"]["model_refresh"]
    assert job["enabled"] is False
    assert job["next_execution_at"] is None
    assert mm.format_schedule(job["schedule"]) == "Weekly on Tue, Sat at 04:30 (UTC)"

    ok, _ = await service.toggle_job("model_refresh")
    assert ok
    job = service.snapshot()["jobs"]["model_refresh"]
    assert job["enabled"] is True
    # Saturday 12:00 -> Saturday 04:30 has passed, Tuesday 04:30 comes first.
    assert job["next_execution_at"] == ISO(datetime(2026, 1, 6, 4, 30, tzinfo=timezone.utc))

    # Editing helpers keep the enabled job and recompute the boundary.
    ok, _ = await service.set_interval("model_refresh", "minutes", "45")
    assert ok and service.snapshot()["jobs"]["model_refresh"]["schedule"]["every"] == 45
    ok, _ = await service.set_clock("model_refresh", "daily", "03:00")
    assert ok and service.snapshot()["jobs"]["model_refresh"]["schedule"]["kind"] == "daily"
    ok, _ = await service.set_clock("model_refresh", "weekly", "04:30")
    assert ok and service.snapshot()["jobs"]["model_refresh"]["schedule"]["kind"] == "weekly"
    ok, _ = await service.set_weekday("model_refresh", 2)
    assert ok and 2 in service.snapshot()["jobs"]["model_refresh"]["schedule"]["weekdays"]
    ok, _ = await service.set_weekday("model_refresh", 2)
    assert ok and 2 not in service.snapshot()["jobs"]["model_refresh"]["schedule"]["weekdays"]
    ok, _ = await service.set_mode("model_refresh", "hours")
    assert ok and service.snapshot()["jobs"]["model_refresh"]["schedule"]["kind"] == "hours"
    ok, _ = await service.toggle_job("model_refresh")
    assert ok
    assert service.snapshot()["jobs"]["model_refresh"]["enabled"] is False
    assert service.snapshot()["jobs"]["model_refresh"]["next_execution_at"] is None

    bad, message = await service.set_interval("model_refresh", "minutes", "0")
    assert bad is False and "1 to 1440" in message
    bad, message = await service.set_clock("model_refresh", "daily", "25:99")
    assert bad is False
    bad, _ = await service.set_mode("model_refresh", "yearly")
    assert bad is False


@pytest.mark.asyncio
async def test_schedules_and_results_persist_across_restart(env, monkeypatch):
    store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a"]), None),
                ("error", [], {"http_status": 402, "retry_after": 600}),
            ],
        },
    )
    service = mm.get_service()
    await service.update_job(
        "model_refresh", enabled=True,
        schedule={"kind": "weekly", "weekdays": [1, 5], "hour": 4, "minute": 30, "timezone": "UTC"},
    )
    await service.update_job("model_testing", enabled=True)
    await service.run_manual("model_refresh")
    await service.run_manual("model_refresh")  # quota block + recovery_due
    before = service.snapshot()
    assert before["provider_blocks"]["openrouter"]["kind"] == "quota"
    assert before["recovery_due_at"] == ISO(clock["now"] + timedelta(seconds=600))

    mm.reset_for_tests()
    assert mm.get_service().is_loaded() is False
    loaded = await mm.load()
    after = mm.get_service().snapshot()
    for job in mm.JOB_IDS:
        assert after["jobs"][job]["enabled"] == before["jobs"][job]["enabled"]
        assert after["jobs"][job]["schedule"] == before["jobs"][job]["schedule"]
        assert after["jobs"][job]["next_execution_at"] == before["jobs"][job]["next_execution_at"]
        assert after["jobs"][job]["last_execution_at"] == before["jobs"][job]["last_execution_at"]
    assert after["jobs"]["model_refresh"]["last_result"]["manual"] is True
    assert after["catalogs"]["openrouter"]["models"] == ["model-a"]
    assert after["provider_blocks"]["openrouter"]["kind"] == "quota"
    assert after["provider_blocks"]["openrouter"]["until"] == before["provider_blocks"]["openrouter"]["until"]
    assert after["recovery_due_at"] == before["recovery_due_at"]
    assert loaded["jobs"]["model_refresh"]["enabled"] is True
    assert "secret-key" not in store.documents[mm.DOCUMENT_KEY]


@pytest.mark.asyncio
async def test_invalid_or_unreadable_persisted_state_falls_back_safely(env):
    store, _clock = env
    await mm.load()
    store.documents[mm.DOCUMENT_KEY] = "{not-json"
    mm.reset_for_tests()
    await mm.load()
    assert all(not job["enabled"] for job in mm.get_service().snapshot()["jobs"].values())

    store.documents[mm.DOCUMENT_KEY] = (
        '{"schema_version":1,"jobs":{"model_refresh":{"enabled":true,'
        '"schedule":{"kind":"bogus"}}}}'
    )
    mm.reset_for_tests()
    await mm.load()
    job = mm.get_service().snapshot()["jobs"]["model_refresh"]
    assert job["enabled"] is True
    assert job["schedule"]["kind"] == "hours"  # persisted invalid schedule -> safe default

    store.readable = False
    mm.reset_for_tests()
    await mm.load()
    assert mm.get_service().snapshot()["jobs"]["model_refresh"]["enabled"] is False


# ── overlap / duplicate / catch-up prevention ───────────────────────────────

@pytest.mark.asyncio
async def test_single_flight_prevents_manual_and_scheduled_overlap(env, monkeypatch):
    _store, clock = env
    service = mm.get_service()
    await service.ensure_loaded()
    await _force_due(service, "model_refresh")
    executed: list[str] = []

    async def fake_execute(job, *, manual, only_providers=None):
        executed.append(f"{job}:{manual}")
        return {"ok": True, "steps": {}}

    monkeypatch.setattr(service, "_execute_job", fake_execute)

    assert service.try_claim("provider_update") is True
    assert service.is_running() is True
    assert service.is_running("provider_update") is True
    assert service.try_claim("provider_update") is False
    assert (await service.run_manual("model_refresh"))["error"] == "already_running"
    assert await service.take_due(clock["now"]) == []
    service.release("provider_update")
    assert service.is_running() is False
    assert service.try_claim("provider_update") is True
    service.release("provider_update")
    assert service.is_running() is False

    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["model_refresh"]
    # The boundary advanced BEFORE execution; a same-time wake is a no-op.
    assert service.snapshot()["jobs"]["model_refresh"]["next_execution_at"] > ISO(clock["now"])
    assert await service.take_due(clock["now"]) == []
    assert executed == []
    await service.execute_actions(actions)
    assert executed == ["model_refresh:False"]
    assert service.is_running() is False


@pytest.mark.asyncio
async def test_due_jobs_older_than_catchup_window_are_skipped_not_replayed(env, monkeypatch):
    _store, clock = env
    service = mm.get_service()
    await service.ensure_loaded()
    now = clock["now"]
    async with service._lock:
        job = service._state["jobs"]["provider_update"]
        job["enabled"] = True
        job["next_execution_at"] = ISO(now - timedelta(seconds=mm.MAX_CATCHUP_SECONDS + 5))
    executed: list[str] = []

    async def fake_execute(kind, *, manual, only_providers=None):
        executed.append(kind)
        return {"ok": True}

    monkeypatch.setattr(service, "_execute_job", fake_execute)
    assert await service.take_due(now) == []
    snapshot = service.snapshot()["jobs"]["provider_update"]
    assert snapshot["last_result"]["skipped"] == "missed_during_downtime"
    assert snapshot["last_result"]["ok"] is False
    assert snapshot["next_execution_at"] > ISO(now)
    assert executed == []

    # A small scheduler delay inside the grace window still runs once.
    async with service._lock:
        job = service._state["jobs"]["model_refresh"]
        job["enabled"] = True
        job["next_execution_at"] = ISO(now - timedelta(seconds=10))
    actions = await service.take_due(now)
    assert [a["kind"] for a in actions] == ["model_refresh"]
    await service.execute_actions(actions)
    assert executed == ["model_refresh"]

    # Repeated wake at the same time never duplicates the occurrence.
    assert await service.take_due(now) == []
    assert executed == ["model_refresh"]


@pytest.mark.asyncio
async def test_combined_due_consumes_overlapping_individual_schedules(env, monkeypatch):
    _store, clock = env
    service = mm.get_service()
    await service.ensure_loaded()
    now = clock["now"]
    await _force_due(service, "provider_update", "model_refresh", "model_testing", "combined")

    async def fake_execute(kind, *, manual, only_providers=None):
        assert kind == "combined"
        return {
            "ok": True,
            "partial": False,
            "recovery_status": "healthy",
            "steps": {
                "provider_update": {"ok": True, "partial": False},
                "model_refresh": {"ok": True, "partial": False},
                "model_testing": {"ok": True, "partial": False, "passed": 1},
            },
        }

    monkeypatch.setattr(service, "_execute_job", fake_execute)
    actions = await service.take_due(now)
    assert len(actions) == 1
    assert actions[0]["kind"] == "combined"
    assert actions[0]["consumed"] == ["provider_update", "model_refresh", "model_testing"]
    for job in mm.JOB_IDS:
        assert service.snapshot()["jobs"][job]["next_execution_at"] > ISO(now)
    await service.execute_actions(actions)
    snapshot = service.snapshot()
    assert snapshot["jobs"]["combined"]["last_result"]["ok"] is True
    for other in ("provider_update", "model_refresh", "model_testing"):
        assert snapshot["jobs"][other]["last_result"]["via"] == "combined"
        assert snapshot["jobs"][other]["last_execution_at"] == ISO(now)
    # No duplicate testing/discovery job follows the combined execution.
    assert await service.take_due(now) == []


# ── combined workflow ordering and shared catalog reuse ─────────────────────

@pytest.mark.asyncio
async def test_combined_workflow_order_and_no_duplicate_discovery(env, monkeypatch):
    _store, _clock = env
    statuses = [_status("openrouter")]
    calls = _setup_discovery(
        monkeypatch,
        statuses,
        probe_plans={"openrouter": [_status("openrouter")]},
        fetch_plans={"openrouter": [("ok", _models("openrouter", ["model-a"]), None)]},
    )
    pm = _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    test_calls = _install_fake_tester(monkeypatch, {("openrouter", "model-a"): "AVAILABLE"})
    service = mm.get_service()

    result = await service.run_manual("combined")
    assert result["ok"] is True
    assert result["workflow"] == [
        "provider_update", "model_refresh", "model_testing", "pool_update",
    ]
    assert list(result["steps"]) == ["provider_update", "model_refresh", "model_testing"]
    # Probe once, fetch the catalog once; Model Testing reuses the refreshed
    # catalog and does not discover the same provider a second time.
    assert calls["probe"] == ["openrouter"]
    assert calls["fetch"] == ["openrouter"]
    assert test_calls == [("openrouter", "model-a")]
    assert pm.get_model_candidates("openrouter") == ["model-a"]
    assert result["recovery_status"] == "healthy"
    assert result["steps"]["model_testing"]["snapshot_saved"] is True


# ── provider recovery: quota, rate-limit waits, auth, user-disabled ─────────

@pytest.mark.asyncio
async def test_quota_block_waits_for_retry_time_then_recovers_into_runtime_pool(env, monkeypatch):
    _store, clock = env
    statuses = [_status("openrouter"), _status("groq")]
    calls = _setup_discovery(
        monkeypatch,
        statuses,
        probe_plans={"openrouter": [_status("openrouter")], "groq": [_status("groq")]},
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a", "model-b"]), None),
                ("error", [], {"http_status": 402, "retry_after": 600}),
                ("ok", _models("openrouter", ["model-a", "model-b"]), None),
            ],
            "groq": [
                ("ok", _models("groq", ["llama-a"]), None),
                ("ok", _models("groq", ["llama-a"]), None),
            ],
        },
    )
    pm = _manager(
        monkeypatch,
        ("openrouter", {"default_model": "primary"}),
        ("groq", {"default_model": "primary"}),
    )
    test_calls = _install_fake_tester(
        monkeypatch,
        {
            ("openrouter", "model-a"): "AVAILABLE",
            ("openrouter", "model-b"): "AVAILABLE",
            ("groq", "llama-a"): "AVAILABLE",
        },
    )
    service = mm.get_service()
    await service.update_job("model_testing", enabled=True)
    await service.update_job("combined", enabled=True)
    await service.run_manual("model_refresh")
    failed = await service.run_manual("model_refresh")
    failed_openrouter = {p["provider"]: p for p in failed["providers"]}["openrouter"]
    assert failed_openrouter["error_class"] == "quota"
    assert failed_openrouter["reason"] == "quota_exhausted"
    assert failed["summary"]["removed"] == 0
    block = service.snapshot()["provider_blocks"]["openrouter"]
    assert block["kind"] == "quota"
    assert "rate_limit_streak" not in block
    assert block["until"] == ISO(
        clock["now"] + timedelta(seconds=600)
    )
    assert pm.provider_health_state("openrouter")["state"] == "cooling_down"
    waiting = service.waiting_snapshot()
    assert any(w["provider"] == "openrouter" and w["reason"] == "quota_exhausted" for w in waiting)

    # Before the wait expires no recovery action is taken.
    clock["now"] += timedelta(seconds=599)
    assert await service.take_due(clock["now"]) == []

    # Once eligible, the existing scheduler wake triggers recovery for that
    # provider only, refreshes its catalog, retests and restores runtime pool.
    pm.set_model_candidates("groq", ["llama-existing"])
    clock["now"] += timedelta(seconds=1)
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["recovery"]
    assert actions[0]["providers"] == ["openrouter"]
    await service.execute_actions(actions)

    snapshot = service.snapshot()
    assert "openrouter" not in snapshot["provider_blocks"]
    assert snapshot["recovery_due_at"] is None
    assert snapshot["last_recovery"]["ok"] is True
    assert snapshot["last_recovery"]["recovery_status"] == "healthy"
    assert pm.get_model_candidates("openrouter") == ["model-a", "model-b"]
    assert pm.get_model_candidates("groq") == ["llama-existing"]  # preserved
    assert pm.provider_health_state("openrouter")["state"] == "healthy"
    assert service.waiting_snapshot() == []
    assert calls["fetch"].count("openrouter") >= 3
    assert     calls["fetch"].count("groq") == 2  # groq was never re-discovered during recovery
    assert ("openrouter", "model-a") in test_calls


@pytest.mark.asyncio
async def test_rate_limited_model_wait_skips_then_recovers_after_retry_after(env, monkeypatch):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        probe_plans={"openrouter": [_status("openrouter")]},
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a", "model-b"]), None),
                ("ok", _models("openrouter", ["model-a", "model-b"]), None),
                ("ok", _models("openrouter", ["model-a", "model-b"]), None),
            ],
        },
    )
    pm = _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    plan: dict[tuple[str, str], Any] = {
        ("openrouter", "model-a"): "AVAILABLE",
        ("openrouter", "model-b"): {"status": "RATE_LIMITED", "retry_after": 120},
    }
    test_calls = _install_fake_tester(monkeypatch, plan)
    service = mm.get_service()
    await service.update_job("model_testing", enabled=True)
    await service.run_manual("model_refresh")

    first = await service.run_manual("model_testing")
    assert first["failed"] == 1 and first["rate_limited"] == 1
    assert first["passed"] == 1
    waiting = first["waiting_for_cooldown"]
    assert any(w["provider"] == "openrouter" and w["model"] == "model-b" for w in waiting)
    assert service.snapshot()["model_waits"]["openrouter"]["model-b"]["until"] == ISO(
        clock["now"] + timedelta(seconds=120)
    )
    assert pm.get_model_candidates("openrouter") == ["model-a"]
    assert service.snapshot()["recovery_due_at"] == ISO(clock["now"] + timedelta(seconds=120))

    # While cooling, the pair is skipped without a provider call.
    plan[("openrouter", "model-b")] = "AVAILABLE"
    before_calls = list(test_calls)
    second = await service.run_manual("model_testing")
    assert ("openrouter", "model-b") not in test_calls[len(before_calls):]
    assert second["skipped"] >= 1
    assert second["passed"] >= 1
    assert all(
        not (r.get("provider") == "openrouter" and r.get("model") == "model-b")
        for r in second.get("results") or []
    )  # skipped pairs are not tested or reported as provider results

    # After Retry-After the scheduler-driven recovery restores the model.
    plan[("openrouter", "model-b")] = "AVAILABLE"
    clock["now"] += timedelta(seconds=121)
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["recovery"]
    await service.execute_actions(actions)
    snapshot = service.snapshot()
    assert snapshot["model_waits"].get("openrouter") is None
    test_result = snapshot["jobs"]["model_testing"]["last_result"]
    assert test_result["recovered"] == [{"provider": "openrouter", "model": "model-b"}]
    assert pm.get_model_candidates("openrouter") == ["model-a", "model-b"]
    assert pm.provider_health_state("openrouter")["state"] == "healthy"


@pytest.mark.asyncio
async def test_auth_failure_is_not_auto_retried_and_manual_recheck_recovers(env, monkeypatch):
    _store, clock = env
    statuses = [_status("openrouter")]
    calls = _setup_discovery(
        monkeypatch,
        statuses,
        probe_plans={"openrouter": [_status("openrouter")]},
        fetch_plans={"openrouter": [("ok", _models("openrouter", ["model-a"]), None)]},
    )
    pm = _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    _install_fake_tester(monkeypatch, {("openrouter", "model-a"): "AUTH_ERROR"})
    service = mm.get_service()
    await service.update_job("model_testing", enabled=True)
    await service.run_manual("model_refresh")

    result = await service.run_manual("model_testing")
    assert result["failed"] == 1 and result["auth_error"] == 1
    assert service.snapshot()["provider_blocks"]["openrouter"]["kind"] == "auth"
    assert service.snapshot()["recovery_due_at"] is None
    assert pm.provider_health_state("openrouter")["state"] == "disabled"
    assert service.waiting_snapshot() == []  # auth is a permanent block, not a cooldown

    # Automatic testing skips the auth-blocked provider without calling it.
    await _force_due(service, "model_testing")
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["model_testing"]
    await service.execute_actions(actions)
    snapshot = service.snapshot()
    skipped_entry = snapshot["jobs"]["model_testing"]["last_result"]
    assert skipped_entry["skipped_providers"][0]["reason"] == "auth_failed"
    assert snapshot["provider_blocks"]["openrouter"]["kind"] == "auth"

    # Manual provider recheck validates the (now fixed) credential and clears
    # both the maintenance auth block and runtime health.
    manual = await service.run_manual("provider_update")
    assert manual["providers"][0]["status"] == "available"
    assert manual["providers"][0]["recovered"] is True
    assert "openrouter" not in service.snapshot()["provider_blocks"]
    assert pm.provider_health_state("openrouter")["state"] == "healthy"
    assert calls["probe"] == ["openrouter"]


@pytest.mark.asyncio
async def test_user_disabled_provider_is_never_enabled_or_probed(env, monkeypatch):
    _store, _clock = env
    statuses = [_status("openrouter"), _status("groq")]
    calls = _setup_discovery(
        monkeypatch,
        statuses,
        probe_plans={"openrouter": [_status("openrouter")]},
        fetch_plans={"openrouter": [("ok", _models("openrouter", ["model-a"]), None)]},
    )
    pm = _manager(
        monkeypatch,
        ("openrouter", {"default_model": "primary"}),
        ("groq", {"enabled": False, "default_model": "primary"}),
    )
    pm.set_model_candidates("groq", ["legacy-model"])
    test_calls = _install_fake_tester(
        monkeypatch, {("openrouter", "model-a"): "AVAILABLE"},
    )
    service = mm.get_service()

    update = await service.run_manual("provider_update")
    groq_update = {p["provider"]: p for p in update["providers"]}["groq"]
    assert groq_update["status"] == "skipped"
    assert groq_update["reason"] == "disabled_by_user"
    assert pm.get_provider_config("groq").enabled is False

    await service.run_manual("model_refresh")
    refresh = service.snapshot()["jobs"]["model_refresh"]["last_result"]
    groq_refresh = {p["provider"]: p for p in refresh["providers"]}["groq"]
    assert groq_refresh["skipped"] is True and groq_refresh["reason"] == "disabled_by_user"
    assert service.snapshot()["catalogs"]["openrouter"]["models"] == ["model-a"]

    await service.run_manual("model_testing")
    assert ("groq", "legacy-model") not in test_calls
    assert pm.get_model_candidates("groq") == ["legacy-model"]
    assert pm.get_model_candidates("openrouter") == ["model-a"]
    assert pm.get_provider_config("groq").enabled is False
    assert "groq" not in calls["probe"]
    assert "groq" not in calls["fetch"]


@pytest.mark.asyncio
async def test_manual_streaming_payload_records_waits_without_replacing_snapshot(env, monkeypatch):
    _store, _clock = env
    service = mm.get_service()
    await service.update_job("model_testing", enabled=True)
    payload = {
        "success": True,
        "partial": False,
        "snapshot_saved": True,
        "tested_at": ISO(_clock["now"]),
        "providers": [],
        "models": [],
        "summary": {"total": 1, "available": 1},
        "results": [{"provider": "openrouter", "model": "model-a", "status": "AVAILABLE"}],
    }
    recorded = await service.record_test_payload(payload, source="panel")
    assert recorded["manual"] is True and recorded["source"] == "panel"
    assert recorded["passed"] == 1
    assert service.snapshot()["jobs"]["model_testing"]["last_result"]["manual"] is True
    # Partial streaming payloads must never overwrite a saved snapshot.
    partial = dict(payload, partial=True, snapshot_saved=True)
    await service.record_test_payload(partial, source="panel", persist_artifacts=True)
    stored = await mm.get_service()._store_test_payload(partial)
    assert stored["snapshot_saved"] is False
    assert stored["snapshot_skipped_partial"] is True


# ── shared runtime integrations ─────────────────────────────────────────────

@pytest.mark.asyncio
async def test_task_scheduler_drives_due_maintenance_on_its_existing_wake_loop():
    events: list[str] = []
    started = asyncio.Event()

    class FakeMaintenance:
        def __init__(self):
            self.take_due_calls: list[Any] = []

        def next_due(self):
            return None

        async def take_due(self, reference):
            self.take_due_calls.append(reference)
            return [{"kind": "provider_update"}] if len(self.take_due_calls) == 1 else []

        async def execute_actions(self, actions):
            events.append("started")
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                events.append("cancelled")
                raise

    async def empty_due(*args, **kwargs):
        return []

    repo = InMemoryTaskRepository()
    repo.list_due_tasks = empty_due  # type: ignore[assignment]
    maintenance = FakeMaintenance()
    scheduler = TaskScheduler(repo, 1, maintenance=maintenance)
    now = datetime(2026, 1, 3, 12, 0, tzinfo=timezone.utc)
    await scheduler.run_once(now)
    await asyncio.wait_for(started.wait(), timeout=1.0)
    assert events == ["started"]
    assert maintenance.take_due_calls == [now]
    assert len(scheduler._maintenance_tasks) == 1
    await scheduler.stop()
    assert events == ["started", "cancelled"]
    assert scheduler._maintenance_tasks == set()


@pytest.mark.asyncio
async def test_provider_update_and_model_refresh_do_not_require_a_new_provider_endpoint(env, monkeypatch):
    _store, _clock = env
    # A provider that has no key remains not_configured; probe/refresh never
    # invent an endpoint or call a network client for it.
    statuses = [_status("openrouter"), _status("cohere", has_key=False)]
    calls = _setup_discovery(
        monkeypatch,
        statuses,
        probe_plans={"openrouter": [_status("openrouter")]},
        fetch_plans={"openrouter": [("ok", _models("openrouter", ["model-a"]), None)]},
    )
    service = mm.get_service()
    update = await service.run_manual("provider_update")
    refresh = await service.run_manual("model_refresh")
    assert {p["provider"]: p["status"] for p in update["providers"]}["cohere"] == "not_configured"
    assert {p["provider"]: p["status"] for p in refresh["providers"]}["cohere"] == "not_configured"
    assert calls["probe"] == ["openrouter"]
    assert calls["fetch"] == ["openrouter"]


# ── settings UI ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_settings_ui_exposes_manual_and_automatic_controls(env):
    from backend.bot.handlers import ai as ai_handler
    from backend.helper.panels import get_panel, get_action, get_input

    ai_handler.register(None, 1)
    service = mm.get_service()
    await service.update_job(
        "model_testing", enabled=True,
        schedule={"kind": "minutes", "every": 30, "timezone": "UTC"},
    )
    service._state["providers"]["openrouter"] = {
        "status": "available", "validated": True, "has_key": True,
        "recovered": False, "recovery_status": "healthy",
    }
    title, body, buttons = await ai_handler._ai_model_maintenance_panel_handler(MagicMock(), "")
    assert title == "Model Maintenance"
    assert "**Manual actions**" in body and "**Automatic schedules**" in body
    assert "Test Models" in body and "Refresh Models" in body
    assert "Update Providers" in body and "Refresh Providers and Test Models" in body
    assert "openrouter: available" in body
    assert "Every 30 minutes (UTC)" in body
    assert "**Waiting for cooldown**" in body
    data, labels = _button_data(buttons)
    assert "Test Models" in labels and "Refresh Models" in labels
    assert "action:ai_maint_run:model_refresh" in data
    assert "action:ai_maint_run:provider_update" in data
    assert "action:ai_maint_combined" in data
    assert "panel:ai_maint_job:model_testing" in data

    job_title, job_body, job_buttons = await ai_handler._ai_maint_job_panel_handler(
        MagicMock(), "model_testing",
    )
    assert job_title == mm.JOB_LABELS["model_testing"]
    assert "Status · On" in job_body
    assert "Schedule · Every 30 minutes (UTC)" in job_body
    assert "Last execution ·" in job_body and "Next ·" in job_body
    job_data, _job_labels = _button_data(job_buttons)
    assert "action:ai_maint_toggle:model_testing" in job_data
    assert "action:ai_maint_run:model_testing" in job_data
    for mode in ("minutes", "hours", "daily", "weekly"):
        assert f"action:ai_maint_mode:model_testing:{mode}" in job_data
    assert "input:ai_maint:model_testing_minutes" in job_data
    assert "action:ai_maint_weekday:model_testing:5" in job_data

    # Existing callbacks/panels stay registered, alongside the new maintenance ones.
    assert get_panel("ai_model_maintenance") is not None
    assert get_panel("ai_maint_job") is not None
    assert get_panel("ai_model_fallback") is not None
    assert get_action("ai_test_models") is not None
    assert get_action("ai_refresh_providers") is not None
    assert get_action("ai_refresh_models") is not None
    assert get_action("ai_maint_run") is not None
    assert get_action("ai_maint_combined") is not None
    assert get_input("ai_maint", "model_refresh_minutes") is not None
    assert get_input("ai_maint", "combined_weekly_time") is not None


@pytest.mark.asyncio
async def test_settings_ui_toggle_mode_and_weekday_actions_work_without_restart(env):
    from backend.bot.handlers import ai as ai_handler

    ai_handler.register(None, 1)
    service = mm.get_service()
    await service.update_job("provider_update", enabled=False)
    title, body, _buttons = await ai_handler._ai_maint_mode_action(
        MagicMock(), "provider_update:daily", 0,
    )
    assert title == mm.JOB_LABELS["provider_update"]
    assert "Daily at 03:00" in body
    title, body, _ = await ai_handler._ai_maint_toggle_action(
        MagicMock(), "provider_update", 0,
    )
    assert "Status · On" in body
    assert service.snapshot()["jobs"]["provider_update"]["enabled"] is True
    title, body, _ = await ai_handler._ai_maint_weekday_action(
        MagicMock(), "provider_update:5", 0,
    )
    assert "Weekly on" in body
    assert 5 in service.snapshot()["jobs"]["provider_update"]["schedule"]["weekdays"]


# ── quarantine, Retry-After and targeted recovery ───────────────────────────


def test_retry_after_and_iso_quarantine_timestamps_are_parsed():
    assert mm._failure_wait_seconds("RATE_LIMITED", "5") == 5.0
    assert mm._failure_wait_seconds("RATE_LIMITED", 5) == 5.0
    assert mm._failure_wait_seconds("RATE_LIMITED", None) == 60.0
    assert mm._failure_wait_seconds("TIMEOUT", None) == 30.0
    assert mm._failure_wait_seconds("PROVIDER_ERROR", None) == 60.0
    assert mm._parse_dt("2026-01-03T12:00:05Z") == datetime(
        2026, 1, 3, 12, 0, 5, tzinfo=timezone.utc,
    )
    assert mm._parse_dt("2026-01-03T12:00:05+00:00") == datetime(
        2026, 1, 3, 12, 0, 5, tzinfo=timezone.utc,
    )


def test_provider_level_rate_limit_quarantines_after_threshold():
    pm = ProviderManager()
    pm.apply_fallback_settings(
        {"enabled": True, "failure_threshold": 2, "quarantine_seconds": 600}
    )
    pm.record_maintenance_failure("p", "", "RATE_LIMITED", 5)
    assert pm.provider_health_state("p")["state"] == "cooling_down"
    pm.record_maintenance_failure("p", "", "RATE_LIMITED", 5)
    assert pm.provider_health_state("p")["state"] == "quarantined"


@pytest.mark.asyncio
async def test_quarantined_model_is_skipped_until_quarantine_expires(env, monkeypatch):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        probe_plans={"openrouter": [_status("openrouter")]},
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a", "model-b"]), None),
            ],
        },
    )
    pm = _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    pm.apply_fallback_settings(
        {"enabled": True, "failure_threshold": 1, "quarantine_seconds": 600}
    )
    pm._health.record_model_failure("openrouter", "model-a", "rate_limited", 5)
    assert pm.model_health_state("openrouter", "model-a")["state"] == "quarantined"
    test_calls = _install_fake_tester(
        monkeypatch,
        {
            ("openrouter", "model-a"): "AVAILABLE",
            ("openrouter", "model-b"): "AVAILABLE",
        },
    )
    service = mm.get_service()
    await service.update_job("model_testing", enabled=True)
    await service.run_manual("model_refresh")

    result = await service.run_manual("model_testing")
    assert ("openrouter", "model-a") not in test_calls
    assert ("openrouter", "model-b") in test_calls
    assert result["passed"] == 1
    assert any(
        w["provider"] == "openrouter" and w["model"] == "model-a"
        for w in service.waiting_snapshot()
    )

    # Before the 600-second quarantine expires the model is still skipped.
    clock["now"] += timedelta(seconds=599)
    before = list(test_calls)
    await service.run_manual("model_testing")
    assert ("openrouter", "model-a") not in test_calls[len(before):]

    # Once the quarantine expires, the due Recovery wake tests it again.
    clock["now"] += timedelta(seconds=2)
    before = list(test_calls)
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["recovery"]
    await service.execute_actions(actions)
    assert test_calls[len(before):] == [("openrouter", "model-a")]
    assert service.snapshot()["last_recovery"]["passed"] == 1


@pytest.mark.asyncio
async def test_repeated_429_escalates_to_quarantine_and_stops_minute_retests(
    env, monkeypatch
):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        probe_plans={"openrouter": [_status("openrouter")]},
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a"]), None),
            ],
        },
    )
    pm = _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    pm.apply_fallback_settings(
        {"enabled": True, "failure_threshold": 2, "quarantine_seconds": 600}
    )
    test_calls = _install_fake_tester(
        monkeypatch,
        {("openrouter", "model-a"): {"status": "RATE_LIMITED", "retry_after": 5}},
    )
    service = mm.get_service()
    await service.update_job("model_testing", enabled=True)
    await service.run_manual("model_refresh")

    first = await service.run_manual("model_testing")
    assert first["rate_limited"] == 1
    assert service.snapshot()["model_waits"]["openrouter"]["model-a"]["until"] == ISO(
        clock["now"] + timedelta(seconds=5)
    )

    # The next minute wake sees the elapsed 5-second Retry-After; the second
    # 429 quarantines the model and the persisted wait becomes 600 seconds.
    clock["now"] += timedelta(seconds=60)
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["recovery"]
    await service.execute_actions(actions)
    assert test_calls.count(("openrouter", "model-a")) == 2
    snapshot = service.snapshot()
    assert snapshot["model_waits"]["openrouter"]["model-a"]["until"] == ISO(
        clock["now"] + timedelta(seconds=600)
    )
    # The automatic recovery consumed the global 60-minute gate, so the next
    # automatic model test cannot run before both quarantine and gate expire.
    assert snapshot["recovery_due_at"] == ISO(
        clock["now"] + timedelta(seconds=mm.SCHEDULED_TEST_MIN_INTERVAL_SECONDS)
    )
    assert pm.model_health_state("openrouter", "model-a")["state"] == "quarantined"

    # Following minute wakes do not invoke recovery or retest the model.
    for _ in range(5):
        clock["now"] += timedelta(seconds=60)
        assert await service.take_due(clock["now"]) == []
    assert test_calls.count(("openrouter", "model-a")) == 2

    # Once the model quarantine expires the model is eligible again, but the
    # global gate still blocks Recovery until its 60-minute boundary.
    clock["now"] += timedelta(seconds=301)
    assert service._active_skip_pairs(clock["now"]) == set()
    assert await service.take_due(clock["now"]) == []
    assert test_calls.count(("openrouter", "model-a")) == 2

    clock["now"] += timedelta(seconds=3000)
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["recovery"]
    await service.execute_actions(actions)
    assert test_calls.count(("openrouter", "model-a")) == 3


@pytest.mark.asyncio
async def test_recovery_skips_full_model_testing_when_no_eligible_models_exist(
    env, monkeypatch
):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        probe_plans={"openrouter": [_status("openrouter")]},
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a", "model-b"]), None),
            ],
        },
    )
    pm = _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    pm.apply_fallback_settings(
        {"enabled": True, "failure_threshold": 1, "quarantine_seconds": 600}
    )
    for model in ("model-a", "model-b"):
        pm._health.record_model_failure("openrouter", model, "rate_limited", 5)

    async def must_not_run(*_args, **_kwargs):
        raise AssertionError("full model testing must not run without eligible models")

    monkeypatch.setattr(model_tester, "test_all_models", must_not_run)
    service = mm.get_service()
    await service.update_job("model_testing", enabled=True)
    await service.run_manual("model_refresh")
    async with service._lock:
        service._state["model_waits"]["openrouter"] = {
            "model-a": {
                "until": ISO(clock["now"] - timedelta(seconds=1)),
                "reason": "rate_limited",
            }
        }
        service._state["recovery_due_at"] = ISO(
            clock["now"] - timedelta(seconds=1)
        )

    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["recovery"]
    await service.execute_actions(actions)

    snapshot = service.snapshot()
    test_step = snapshot["jobs"]["model_testing"]["last_result"]
    assert test_step["skipped_no_eligible"] is True
    assert test_step["snapshot_saved"] is False
    assert test_step["passed"] == 0
    assert snapshot["recovery_due_at"] == ISO(
        clock["now"] + timedelta(seconds=600)
    )
    assert any(
        w["provider"] == "openrouter" and w["reason"] == "quarantined"
        for w in test_step["waiting_for_cooldown"]
    )


@pytest.mark.asyncio
async def test_recovery_still_tests_eligible_model_while_skipping_quarantined(
    env, monkeypatch
):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        probe_plans={"openrouter": [_status("openrouter")]},
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a", "model-b"]), None),
            ],
        },
    )
    pm = _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    pm.apply_fallback_settings(
        {"enabled": True, "failure_threshold": 1, "quarantine_seconds": 600}
    )
    pm._health.record_model_failure("openrouter", "model-a", "rate_limited", 5)
    test_calls = _install_fake_tester(
        monkeypatch,
        {
            ("openrouter", "model-a"): "AVAILABLE",
            ("openrouter", "model-b"): "AVAILABLE",
        },
    )
    service = mm.get_service()
    await service.update_job("model_testing", enabled=True)
    await service.run_manual("model_refresh")
    async with service._lock:
        service._state["model_waits"]["openrouter"] = {
            "model-a": {
                "until": ISO(clock["now"] - timedelta(seconds=1)),
                "reason": "rate_limited",
            }
        }
        service._state["recovery_due_at"] = ISO(
            clock["now"] - timedelta(seconds=1)
        )

    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["recovery"]
    await service.execute_actions(actions)

    # Model-only recovery targets the expired pair only; a quarantined model
    # must not cause healthy siblings to be re-tested.
    assert test_calls == []
    test_step = service.snapshot()["jobs"]["model_testing"]["last_result"]
    assert test_step["skipped_no_eligible"] is True
    assert test_step["passed"] == 0
    assert pm.model_health_state("openrouter", "model-a")["state"] == "quarantined"

    # Manual testing still covers the eligible sibling without touching the
    # quarantined model.
    clock["now"] += timedelta(seconds=599)
    await service.run_manual("model_testing")
    assert test_calls == [("openrouter", "model-b")]
    assert pm.model_health_state("openrouter", "model-a")["state"] == "quarantined"

    # After the quarantine expires, targeted Recovery tests only model-a.
    clock["now"] += timedelta(seconds=2)
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["recovery"]
    await service.execute_actions(actions)
    assert test_calls == [("openrouter", "model-b"), ("openrouter", "model-a")]
    assert service.snapshot()["last_recovery"]["passed"] == 1


@pytest.mark.asyncio
async def test_daily_scheduled_full_model_testing_still_runs_at_configured_time(
    env, monkeypatch
):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a"]), None),
            ],
        },
    )
    _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    test_calls = _install_fake_tester(
        monkeypatch, {("openrouter", "model-a"): "AVAILABLE"},
    )
    service = mm.get_service()
    ok, _ = await service.update_job(
        "model_testing",
        enabled=True,
        schedule={"kind": "daily", "hour": 3, "minute": 30, "timezone": "Asia/Tehran"},
    )
    assert ok
    await service.run_manual("model_refresh")
    async with service._lock:
        service._state["jobs"]["model_testing"]["next_execution_at"] = ISO(
            clock["now"]
        )

    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["model_testing"]
    await service.execute_actions(actions)

    assert test_calls == [("openrouter", "model-a")]
    job = service.snapshot()["jobs"]["model_testing"]
    assert job["enabled"] is True
    assert job["schedule"] == {
        "kind": "daily", "hour": 3, "minute": 30, "timezone": "Asia/Tehran",
    }
    assert job["next_execution_at"] > ISO(clock["now"])


@pytest.mark.asyncio
async def test_recovery_failure_does_not_disable_future_scheduled_tests(
    env, monkeypatch
):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a"]), None),
            ],
        },
    )
    _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    service = mm.get_service()
    await service.update_job(
        "model_testing",
        enabled=True,
        schedule={"kind": "daily", "hour": 3, "minute": 30, "timezone": "Asia/Tehran"},
    )
    await service.run_manual("model_refresh")
    future = clock["now"] + timedelta(hours=1)
    async with service._lock:
        service._state["jobs"]["model_testing"]["next_execution_at"] = ISO(future)
        service._state["model_waits"]["openrouter"] = {
            "model-a": {
                "until": ISO(clock["now"] - timedelta(seconds=1)),
                "reason": "rate_limited",
            }
        }
        service._state["recovery_due_at"] = ISO(
            clock["now"] - timedelta(seconds=1)
        )

    real_test_all_models = model_tester.test_all_models

    async def failed_test(*_args, **_kwargs):
        raise RuntimeError("model validation failed")

    # Model-only recovery never calls Provider Update/Model Refresh; fail the
    # targeted model validation instead.
    monkeypatch.setattr(model_tester, "test_all_models", failed_test)
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["recovery"]
    await service.execute_actions(actions)

    snapshot = service.snapshot()
    job = snapshot["jobs"]["model_testing"]
    assert snapshot["last_recovery"]["ok"] is False
    assert job["enabled"] is True
    assert job["schedule"] == {
        "kind": "daily", "hour": 3, "minute": 30, "timezone": "Asia/Tehran",
    }
    assert job["next_execution_at"] == ISO(future)
    assert service._recovery_inflight is False
    assert service.is_running() is False

    test_calls = _install_fake_tester(
        monkeypatch, {("openrouter", "model-a"): "AVAILABLE"},
    )
    monkeypatch.setattr(model_tester, "test_all_models", real_test_all_models)
    clock["now"] = future
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["model_testing"]
    await service.execute_actions(actions)
    assert test_calls == [("openrouter", "model-a")]


@pytest.mark.asyncio
async def test_legacy_maintenance_state_and_model_waits_remain_compatible(env):
    store, clock = env
    until = ISO(clock["now"] + timedelta(seconds=25))
    legacy = {
        "schema_version": 1,
        "jobs": {
            "model_testing": {
                "enabled": True,
                "schedule": {
                    "kind": "daily", "hour": 3, "minute": 30, "timezone": "Asia/Tehran",
                },
                "last_execution_at": ISO(clock["now"] - timedelta(days=1)),
                "next_execution_at": ISO(clock["now"] + timedelta(hours=1)),
                "last_result": {"ok": True, "passed": 3},
            }
        },
        "catalogs": {},
        "providers": {},
        "model_waits": {
            "openrouter": {
                "model-a": {
                    "until": until,
                    "reason": "rate_limited",
                    "legacy_extra": "preserved-ignored",
                }
            }
        },
        "provider_blocks": {},
        "recovery_due_at": until,
        "last_recovery": {"ok": False},
    }
    store.documents[mm.DOCUMENT_KEY] = json.dumps(legacy)
    await mm.load()
    service = mm.get_service()
    snapshot = service.snapshot()
    assert snapshot["jobs"]["model_testing"]["enabled"] is True
    assert snapshot["jobs"]["model_testing"]["schedule"]["hour"] == 3
    assert snapshot["jobs"]["model_testing"]["schedule"]["minute"] == 30
    assert snapshot["jobs"]["model_testing"]["schedule"]["timezone"] == "Asia/Tehran"
    assert snapshot["jobs"]["combined"]["enabled"] is False
    assert snapshot["model_waits"]["openrouter"]["model-a"] == {
        "until": until, "reason": "rate_limited",
    }
    assert snapshot["recovery_due_at"] == until
    assert snapshot["last_recovery"] == {"ok": False}
    assert ("openrouter", "model-a") in service._active_skip_pairs(clock["now"])


# ── split catalog persistence and legacy migration ───────────────────────────

def _legacy_combined_document(clock) -> tuple[dict[str, Any], str]:
    state = mm.default_state("UTC")
    state["updated_at"] = ISO(clock["now"])
    state["jobs"]["model_refresh"]["enabled"] = True
    state["jobs"]["model_refresh"]["next_execution_at"] = ISO(
        clock["now"] + timedelta(hours=6)
    )
    models = ["vendor/model-a", "vendor/model-b"]
    metadata = {
        model_id: {
            "name": f"Display {model_id}",
            "context_length": 8192,
            "is_free": False,
            "capabilities": ["chat", "tools"],
        }
        for model_id in models
    }
    state["catalogs"] = {
        "openrouter": {
            "models": list(models),
            "metadata": copy.deepcopy(metadata),
            "ever_seen": ["vendor/model-a", "vendor/model-b", "vendor/older"],
            "status": "ok",
            "updated_at": ISO(clock["now"]),
            "last_known_good": {
                "models": list(models),
                "metadata": copy.deepcopy(metadata),
                "updated_at": ISO(clock["now"]),
            },
        }
    }
    raw = json.dumps(state, separators=(",", ":"), sort_keys=True, default=str)
    return state, raw


@pytest.mark.asyncio
async def test_legacy_combined_document_migrates_catalogs_without_data_loss(env):
    store, clock = env
    legacy_state, legacy_raw = _legacy_combined_document(clock)
    store.documents[mm.DOCUMENT_KEY] = legacy_raw
    await mm.load()
    service = mm.get_service()
    assert store.writes == []
    assert service.snapshot()["catalogs"] == legacy_state["catalogs"]

    ok, _ = await service.update_job(
        "model_refresh", schedule={"kind": "hours", "every": 12, "timezone": "UTC"}
    )
    assert ok is True
    assert [key for key, _ in store.writes] == [
        mm.CATALOGS_DOCUMENT_KEY, mm.DOCUMENT_KEY,
    ]
    catalog_doc = json.loads(store.documents[mm.CATALOGS_DOCUMENT_KEY])
    runtime_doc = json.loads(store.documents[mm.DOCUMENT_KEY])
    assert catalog_doc["catalogs"] == legacy_state["catalogs"]
    assert catalog_doc["catalogs"]["openrouter"]["last_known_good"] == (
        legacy_state["catalogs"]["openrouter"]["last_known_good"]
    )
    assert "catalogs" not in runtime_doc
    assert runtime_doc["jobs"]["model_refresh"]["schedule"]["every"] == 12

    writes_before = len(store.writes)
    mm.reset_for_tests()
    await mm.load()
    restored = mm.get_service().snapshot()
    assert restored["catalogs"] == legacy_state["catalogs"]
    assert restored["jobs"]["model_refresh"]["schedule"]["every"] == 12
    await mm.get_service()._persist_locked()
    assert len(store.writes) == writes_before


@pytest.mark.asyncio
async def test_runtime_only_writes_exclude_catalogs_after_migration(env, monkeypatch):
    store, clock = env
    legacy_state, legacy_raw = _legacy_combined_document(clock)
    store.documents[mm.DOCUMENT_KEY] = legacy_raw
    service = mm.get_service()
    await service.load()
    ok, _ = await service.update_job(
        "model_refresh", schedule={"kind": "hours", "every": 12, "timezone": "UTC"}
    )
    assert ok is True
    catalog_before = store.documents[mm.CATALOGS_DOCUMENT_KEY]
    store.writes.clear()

    async with service._lock:
        service._state["jobs"]["model_testing"]["enabled"] = True
        service._state["model_waits"]["openrouter"] = {
            "model-a": {
                "until": ISO(clock["now"] - timedelta(seconds=1)),
                "reason": "rate_limited",
            }
        }
        service._state["recovery_due_at"] = ISO(clock["now"] - timedelta(seconds=1))

    async def fake_combined(*_args, **_kwargs):
        return {"ok": True, "steps": {}, "recovery_status": "healthy"}

    monkeypatch.setattr(service, "_do_combined", fake_combined)
    actions = await service.take_due(clock["now"])
    assert [action["kind"] for action in actions] == ["recovery"]
    await service.execute_actions(actions)

    assert [key for key, _ in store.writes] == [mm.DOCUMENT_KEY, mm.DOCUMENT_KEY]
    assert store.documents[mm.CATALOGS_DOCUMENT_KEY] == catalog_before
    for _key, payload in store.writes:
        parsed = json.loads(payload)
        assert "catalogs" not in parsed
        assert "last_known_good" not in payload
        assert len(payload.encode("utf-8")) < 3000
    assert "last_known_good" in service.snapshot()["catalogs"]["openrouter"]
    assert legacy_state["catalogs"]["openrouter"]["models"] == [
        "vendor/model-a", "vendor/model-b",
    ]


@pytest.mark.asyncio
async def test_catalog_document_written_only_on_semantic_catalog_change(env, monkeypatch):
    store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a", "model-b"]), None),
                ("ok", _models("openrouter", ["model-a", "model-b"]), None),
                ("ok", _models("openrouter", ["model-a", "model-b", "model-c"]), None),
            ],
        },
    )
    service = mm.get_service()
    first = await service.run_manual("model_refresh")
    assert first["summary"]["added"] == 2
    catalog_writes = [w for w in store.writes if w[0] == mm.CATALOGS_DOCUMENT_KEY]
    assert len(catalog_writes) == 1
    catalog_first = store.documents[mm.CATALOGS_DOCUMENT_KEY]

    clock["now"] += timedelta(minutes=1)
    second = await service.run_manual("model_refresh")
    assert second["summary"]["added"] == 0
    assert second["summary"]["removed"] == 0
    catalog_writes = [w for w in store.writes if w[0] == mm.CATALOGS_DOCUMENT_KEY]
    assert len(catalog_writes) == 1
    assert store.documents[mm.CATALOGS_DOCUMENT_KEY] == catalog_first

    clock["now"] += timedelta(minutes=1)
    third = await service.run_manual("model_refresh")
    assert third["summary"]["added"] == 1
    catalog_writes = [w for w in store.writes if w[0] == mm.CATALOGS_DOCUMENT_KEY]
    assert len(catalog_writes) == 2
    catalog_doc = json.loads(store.documents[mm.CATALOGS_DOCUMENT_KEY])
    assert catalog_doc["catalogs"]["openrouter"]["models"] == [
        "model-a", "model-b", "model-c",
    ]
    assert catalog_doc["catalogs"]["openrouter"]["last_known_good"]["models"] == [
        "model-a", "model-b", "model-c",
    ]


@pytest.mark.asyncio
async def test_catalog_migration_write_failure_keeps_legacy_document_intact(env):
    store, clock = env
    legacy_state, legacy_raw = _legacy_combined_document(clock)
    store.documents[mm.DOCUMENT_KEY] = legacy_raw
    service = mm.get_service()
    await service.load()
    store.writes.clear()
    store.fail_keys.add(mm.CATALOGS_DOCUMENT_KEY)

    ok, _ = await service.update_job(
        "model_refresh", schedule={"kind": "hours", "every": 12, "timezone": "UTC"}
    )
    assert ok is False
    assert [key for key, _ in store.writes] == [mm.CATALOGS_DOCUMENT_KEY]
    assert mm.CATALOGS_DOCUMENT_KEY not in store.documents
    assert store.documents[mm.DOCUMENT_KEY] == legacy_raw
    assert service.snapshot()["jobs"]["model_refresh"]["schedule"]["every"] == 6
    assert service.snapshot()["catalogs"] == legacy_state["catalogs"]

    store.fail_keys.clear()
    store.writes.clear()
    ok, _ = await service.update_job(
        "model_refresh", schedule={"kind": "hours", "every": 12, "timezone": "UTC"}
    )
    assert ok is True
    assert [key for key, _ in store.writes] == [
        mm.CATALOGS_DOCUMENT_KEY, mm.DOCUMENT_KEY,
    ]
    assert json.loads(store.documents[mm.CATALOGS_DOCUMENT_KEY])["catalogs"] == (
        legacy_state["catalogs"]
    )
    assert "catalogs" not in json.loads(store.documents[mm.DOCUMENT_KEY])


@pytest.mark.asyncio
async def test_catalog_saved_but_runtime_write_failure_retries_without_catalog_rewrite(env):
    store, clock = env
    legacy_state, legacy_raw = _legacy_combined_document(clock)
    store.documents[mm.DOCUMENT_KEY] = legacy_raw
    service = mm.get_service()
    await service.load()
    store.writes.clear()
    store.fail_keys.add(mm.DOCUMENT_KEY)

    ok, _ = await service.update_job(
        "model_refresh", schedule={"kind": "hours", "every": 12, "timezone": "UTC"}
    )
    assert ok is False
    assert [key for key, _ in store.writes] == [
        mm.CATALOGS_DOCUMENT_KEY, mm.DOCUMENT_KEY,
    ]
    assert mm.CATALOGS_DOCUMENT_KEY in store.documents
    assert store.documents[mm.DOCUMENT_KEY] == legacy_raw
    catalog_saved = store.documents[mm.CATALOGS_DOCUMENT_KEY]
    assert service.snapshot()["jobs"]["model_refresh"]["schedule"]["every"] == 6

    store.fail_keys.clear()
    store.writes.clear()
    ok, _ = await service.update_job(
        "model_refresh", schedule={"kind": "hours", "every": 12, "timezone": "UTC"}
    )
    assert ok is True
    assert [key for key, _ in store.writes] == [mm.DOCUMENT_KEY]
    assert store.documents[mm.CATALOGS_DOCUMENT_KEY] == catalog_saved
    runtime_doc = json.loads(store.documents[mm.DOCUMENT_KEY])
    assert "catalogs" not in runtime_doc
    assert runtime_doc["jobs"]["model_refresh"]["schedule"]["every"] == 12

    mm.reset_for_tests()
    await mm.load()
    restored = mm.get_service().snapshot()
    assert restored["catalogs"] == legacy_state["catalogs"]
    assert restored["jobs"]["model_refresh"]["schedule"]["every"] == 12


@pytest.mark.asyncio
async def test_unreadable_catalog_document_blocks_writes_instead_of_overwriting(env):
    store, clock = env
    legacy_state, legacy_raw = _legacy_combined_document(clock)
    store.documents[mm.DOCUMENT_KEY] = legacy_raw
    store.unreadable_keys.add(mm.CATALOGS_DOCUMENT_KEY)
    service = mm.get_service()
    await service.load()
    assert service.snapshot()["catalogs"] == legacy_state["catalogs"]
    store.writes.clear()

    ok, _ = await service.update_job(
        "model_refresh", schedule={"kind": "hours", "every": 12, "timezone": "UTC"}
    )
    assert ok is False
    assert store.writes == []

    store.unreadable_keys.clear()
    mm.reset_for_tests()
    await mm.load()
    ok, _ = await mm.get_service().update_job(
        "model_refresh", schedule={"kind": "hours", "every": 12, "timezone": "UTC"}
    )
    assert ok is True
    assert [key for key, _ in store.writes] == [
        mm.CATALOGS_DOCUMENT_KEY, mm.DOCUMENT_KEY,
    ]


@pytest.mark.asyncio
async def test_cancelled_scheduled_execution_keeps_runtime_only_persistence(env, monkeypatch):
    store, clock = env
    _legacy_state, legacy_raw = _legacy_combined_document(clock)
    store.documents[mm.DOCUMENT_KEY] = legacy_raw
    service = mm.get_service()
    await service.load()
    ok, _ = await service.update_job(
        "model_refresh", schedule={"kind": "hours", "every": 12, "timezone": "UTC"}
    )
    assert ok is True
    catalog_saved = store.documents[mm.CATALOGS_DOCUMENT_KEY]
    store.writes.clear()
    await _force_due(service, "model_testing")

    async def cancelled(*_args, **_kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(service, "_execute_job", cancelled)
    actions = await service.take_due(clock["now"])
    assert [action["kind"] for action in actions] == ["model_testing"]
    with pytest.raises(asyncio.CancelledError):
        await service.execute_actions(actions)

    assert service.snapshot()["jobs"]["model_testing"]["last_result"]["error"] == "cancelled"
    assert [key for key, _ in store.writes] == [mm.DOCUMENT_KEY, mm.DOCUMENT_KEY]
    assert store.documents[mm.CATALOGS_DOCUMENT_KEY] == catalog_saved
    for _key, payload in store.writes:
        assert "catalogs" not in json.loads(payload)
        assert len(payload.encode("utf-8")) < 3000


@pytest.mark.asyncio
async def test_provider_update_bounds_stored_cooldown_snapshot_but_keeps_live_state(
    env, monkeypatch
):
    store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        probe_plans={"openrouter": [_status("openrouter")]},
    )
    service = mm.get_service()
    await service.ensure_loaded()
    until = ISO(clock["now"] + timedelta(seconds=600))
    waits = {
        f"vendor/model-{index:03d}": {"until": until, "reason": "rate_limited"}
        for index in range(60)
    }
    async with service._lock:
        service._state["model_waits"]["openrouter"] = copy.deepcopy(waits)

    result = await service.run_manual("provider_update")
    assert len(result["waiting_for_cooldown"]) == 60
    assert len(service.waiting_snapshot()) == 60
    assert service.snapshot()["model_waits"]["openrouter"] == waits

    stored = service.snapshot()["jobs"]["provider_update"]["last_result"]
    assert len(stored["waiting_for_cooldown"]) == mm.MAX_STORED_WAITING
    assert stored["waiting_for_cooldown_count"] == 60
    persisted = json.loads(store.documents[mm.DOCUMENT_KEY])
    persisted_result = persisted["jobs"]["provider_update"]["last_result"]
    assert len(persisted_result["waiting_for_cooldown"]) == mm.MAX_STORED_WAITING
    assert persisted_result["waiting_for_cooldown_count"] == 60
    assert len(persisted["model_waits"]["openrouter"]) == 60

    mm.reset_for_tests()
    await mm.load()
    restored = mm.get_service()
    assert len(restored.waiting_snapshot()) == 60
    restored_result = restored.snapshot()["jobs"]["provider_update"]["last_result"]
    assert len(restored_result["waiting_for_cooldown"]) == mm.MAX_STORED_WAITING
    assert restored_result["waiting_for_cooldown_count"] == 60

    from backend.bot.handlers import ai as ai_handler

    lines = ai_handler._maint_result_lines("provider_update", restored_result, limit=50)
    assert "Waiting for cooldown · 60" in lines
    print(
        f"MAINTENANCE_WAITING_SNAPSHOT live=60 stored="
        f"{len(restored_result['waiting_for_cooldown'])} "
        f"runtime_bytes={len(store.documents[mm.DOCUMENT_KEY].encode('utf-8'))}"
    )


@pytest.mark.asyncio
async def test_combined_stored_result_bounds_nested_copies_without_mutating_result(env):
    store, clock = env
    service = mm.get_service()
    await service.ensure_loaded()
    until = ISO(clock["now"] + timedelta(seconds=600))
    waiting = [
        {
            "provider": "openrouter",
            "model": f"vendor/model-{index:03d}",
            "until": until,
            "reason": "rate_limited",
        }
        for index in range(60)
    ]
    auth_failures = [
        {"provider": "openrouter", "model": f"bad-{index:03d}", "reason": "auth_failed"}
        for index in range(45)
    ]
    result = {
        "ok": True,
        "partial": True,
        "recovery_status": "waiting_cooldown",
        "steps": {
            "provider_update": {
                "ok": True,
                "waiting_for_cooldown": copy.deepcopy(waiting),
                "auth_failures": copy.deepcopy(auth_failures),
            },
            "model_refresh": {
                "ok": True,
                "waiting_for_cooldown": copy.deepcopy(waiting),
            },
            "model_testing": {
                "ok": True,
                "waiting_for_cooldown": copy.deepcopy(waiting),
            },
        },
    }
    await service._record_job_result(
        "combined",
        result,
        clock["now"],
        consumed=["provider_update", "model_refresh", "model_testing"],
        recovery=True,
    )
    # The live return value must retain the full report.
    assert len(result["steps"]["model_testing"]["waiting_for_cooldown"]) == 60
    assert len(result["steps"]["provider_update"]["auth_failures"]) == 45

    snapshot = service.snapshot()
    combined = snapshot["jobs"]["combined"]["last_result"]
    for step_name in ("provider_update", "model_refresh", "model_testing"):
        step = combined["steps"][step_name]
        assert len(step["waiting_for_cooldown"]) == mm.MAX_STORED_WAITING
        assert step["waiting_for_cooldown_count"] == 60
        stored_step = snapshot["jobs"][step_name]["last_result"]
        assert len(stored_step["waiting_for_cooldown"]) == mm.MAX_STORED_WAITING
        assert stored_step["waiting_for_cooldown_count"] == 60
    provider_step = combined["steps"]["provider_update"]
    assert len(provider_step["auth_failures"]) == mm.MAX_REPORT_PROVIDERS
    assert provider_step["auth_failures_count"] == 45
    recovery_step = snapshot["last_recovery"]["steps"]["model_testing"]
    assert "waiting_for_cooldown" not in recovery_step
    assert recovery_step["waiting_for_cooldown_count"] == 60
    recovery_provider_step = snapshot["last_recovery"]["steps"]["provider_update"]
    assert "auth_failures" not in recovery_provider_step
    assert recovery_provider_step["auth_failures_count"] == 45
    assert snapshot["last_recovery"]["ok"] is True
    assert snapshot["last_recovery"]["recovery_status"] == "waiting_cooldown"
    persisted = json.loads(store.documents[mm.DOCUMENT_KEY])
    assert "catalogs" not in persisted
    assert "waiting_for_cooldown" not in persisted["last_recovery"]["steps"]["model_testing"]
    assert persisted["last_recovery"]["steps"]["model_testing"]["waiting_for_cooldown_count"] == 60


@pytest.mark.asyncio
async def test_legacy_oversized_snapshots_compact_on_load_and_next_write(env, monkeypatch):
    store, clock = env
    _setup_discovery(monkeypatch, [_status("openrouter")])
    _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    now = clock["now"]
    until = ISO(now + timedelta(seconds=600))
    waiting = [
        {
            "provider": "openrouter",
            "model": f"vendor/model-{index:03d}",
            "until": until,
            "reason": "rate_limited",
        }
        for index in range(60)
    ]
    auth_failures = [
        {"provider": "openrouter", "model": f"bad-{index:03d}", "reason": "auth_failed"}
        for index in range(45)
    ]
    legacy_combined = {
        "ok": True,
        "partial": True,
        "recovery_status": "waiting_cooldown",
        "steps": {
            "provider_update": {
                "ok": True,
                "waiting_for_cooldown": copy.deepcopy(waiting),
                "auth_failures": copy.deepcopy(auth_failures),
            },
            "model_refresh": {
                "ok": True,
                "waiting_for_cooldown": copy.deepcopy(waiting),
            },
            "model_testing": {
                "ok": True,
                "waiting_for_cooldown": copy.deepcopy(waiting),
            },
        },
    }
    waits_map = {
        item["model"]: {"until": until, "reason": "rate_limited"}
        for item in waiting
    }
    provider_blocks = {
        "openrouter": {
            "kind": "rate_limited",
            "reason": "rate_limited",
            "recorded_at": ISO(now),
            "until": until,
        }
    }
    legacy_state = mm.default_state("UTC")
    legacy_state["updated_at"] = ISO(now)
    legacy_state["jobs"]["provider_update"]["last_result"] = {
        "ok": True,
        "waiting_for_cooldown": copy.deepcopy(waiting),
        "auth_failures": copy.deepcopy(auth_failures),
    }
    legacy_state["jobs"]["combined"]["last_result"] = copy.deepcopy(legacy_combined)
    legacy_state["last_recovery"] = copy.deepcopy(legacy_combined)
    legacy_state["model_waits"] = {"openrouter": waits_map}
    legacy_state["provider_blocks"] = copy.deepcopy(provider_blocks)
    catalog_state = {
        "schema_version": 1,
        "updated_at": ISO(now),
        "catalogs": {
            "openrouter": {
                "models": ["vendor/model-000"],
                "metadata": {},
                "ever_seen": ["vendor/model-000"],
                "status": "ok",
                "updated_at": ISO(now),
                "last_known_good": {
                    "models": ["vendor/model-000"],
                    "metadata": {},
                    "updated_at": ISO(now),
                },
            }
        },
    }
    catalog_raw = json.dumps(catalog_state, separators=(",", ":"), sort_keys=True)
    legacy_raw = json.dumps(legacy_state, separators=(",", ":"), sort_keys=True)
    store.documents[mm.DOCUMENT_KEY] = legacy_raw
    store.documents[mm.CATALOGS_DOCUMENT_KEY] = catalog_raw

    await mm.load()
    service = mm.get_service()
    assert store.writes == []
    snapshot = service.snapshot()
    provider_result = snapshot["jobs"]["provider_update"]["last_result"]
    assert len(provider_result["waiting_for_cooldown"]) == mm.MAX_STORED_WAITING
    assert provider_result["waiting_for_cooldown_count"] == 60
    assert len(provider_result["auth_failures"]) == mm.MAX_REPORT_PROVIDERS
    assert provider_result["auth_failures_count"] == 45
    for step_name in ("provider_update", "model_refresh", "model_testing"):
        step = snapshot["jobs"]["combined"]["last_result"]["steps"][step_name]
        assert len(step["waiting_for_cooldown"]) == mm.MAX_STORED_WAITING
        assert step["waiting_for_cooldown_count"] == 60
    recovery = snapshot["last_recovery"]
    assert recovery["ok"] is True
    assert recovery["recovery_status"] == "waiting_cooldown"
    assert "waiting_for_cooldown" not in recovery["steps"]["model_testing"]
    assert recovery["steps"]["model_testing"]["waiting_for_cooldown_count"] == 60
    assert "auth_failures" not in recovery["steps"]["provider_update"]
    assert recovery["steps"]["provider_update"]["auth_failures_count"] == 45
    assert snapshot["model_waits"] == {"openrouter": waits_map}
    assert snapshot["provider_blocks"] == provider_blocks
    assert snapshot["catalogs"] == catalog_state["catalogs"]
    # Live waiting state keeps every wait plus the provider block.
    live_waiting = service.waiting_snapshot()
    assert len(live_waiting) == 61
    assert any(item["model"] == "vendor/model-059" for item in live_waiting)

    ok, _ = await service.update_job("provider_update", enabled=True)
    assert ok is True
    assert [key for key, _ in store.writes] == [mm.DOCUMENT_KEY]
    assert store.documents[mm.CATALOGS_DOCUMENT_KEY] == catalog_raw
    persisted_raw = store.documents[mm.DOCUMENT_KEY]
    persisted = json.loads(persisted_raw)
    persisted_provider = persisted["jobs"]["provider_update"]["last_result"]
    assert len(persisted_provider["waiting_for_cooldown"]) == mm.MAX_STORED_WAITING
    assert persisted_provider["waiting_for_cooldown_count"] == 60
    assert len(persisted_provider["auth_failures"]) == mm.MAX_REPORT_PROVIDERS
    assert len(
        persisted["jobs"]["combined"]["last_result"]["steps"]["model_testing"]["waiting_for_cooldown"]
    ) == mm.MAX_STORED_WAITING
    assert "waiting_for_cooldown" not in persisted["last_recovery"]["steps"]["model_testing"]
    assert persisted["last_recovery"]["steps"]["model_testing"]["waiting_for_cooldown_count"] == 60
    assert persisted["model_waits"] == {"openrouter": waits_map}
    assert persisted["provider_blocks"] == provider_blocks
    assert "catalogs" not in persisted
    assert "last_known_good" not in persisted_raw
    assert len(persisted_raw.encode("utf-8")) < len(legacy_raw.encode("utf-8"))

    mm.reset_for_tests()
    await mm.load()
    reloaded = mm.get_service().snapshot()
    assert reloaded["last_recovery"]["steps"]["model_testing"]["waiting_for_cooldown_count"] == 60
    assert len(reloaded["model_waits"]["openrouter"]) == 60


@pytest.mark.asyncio
async def test_recovery_boundary_write_precedes_execution_and_summary_is_compact(env, monkeypatch):
    store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(monkeypatch, statuses)
    _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    service = mm.get_service()
    await service.update_job("model_testing", enabled=True)
    await service.update_job("combined", enabled=True)
    now = clock["now"]
    expired = ISO(now - timedelta(seconds=1))
    async with service._lock:
        for job in ("model_testing", "combined"):
            service._state["jobs"][job]["next_execution_at"] = ISO(now + timedelta(hours=1))
        service._state["model_waits"]["openrouter"] = {
            "vendor/model-000": {"until": expired, "reason": "rate_limited"},
        }
        service._state["recovery_due_at"] = expired
    store.writes.clear()

    actions = await service.take_due(now)
    assert [action["kind"] for action in actions] == ["recovery"]
    assert actions[0]["providers"] == ["openrouter"]
    # The recovery boundary is persisted before any execution work starts.
    assert len(store.writes) == 1
    boundary = json.loads(store.writes[-1][1])
    assert boundary["recovery_due_at"] is None
    assert "vendor/model-000" in boundary["model_waits"]["openrouter"]

    until = ISO(now + timedelta(seconds=120))
    waiting = [
        {
            "provider": "openrouter",
            "model": f"vendor/model-{index:03d}",
            "until": until,
            "reason": "rate_limited",
        }
        for index in range(60)
    ]

    async def fake_combined(*_args, **_kwargs):
        return {
            "ok": True,
            "partial": False,
            "workflow": ["provider_update", "model_refresh", "model_testing", "pool_update"],
            "steps": {
                "provider_update": {"ok": True, "waiting_for_cooldown": copy.deepcopy(waiting)},
                "model_refresh": {"ok": True, "waiting_for_cooldown": copy.deepcopy(waiting)},
                "model_testing": {
                    "ok": True,
                    "passed": 1,
                    "waiting_for_cooldown": copy.deepcopy(waiting),
                },
            },
            "testing_skipped": False,
            "recovery_status": "healthy",
        }

    monkeypatch.setattr(service, "_do_combined", fake_combined)
    await service.execute_actions(actions)

    assert len(store.writes) == 2
    snapshot = service.snapshot()
    combined = snapshot["jobs"]["combined"]["last_result"]
    for step_name in ("provider_update", "model_refresh", "model_testing"):
        step = combined["steps"][step_name]
        assert len(step["waiting_for_cooldown"]) == mm.MAX_STORED_WAITING
        assert step["waiting_for_cooldown_count"] == 60
    recovery = snapshot["last_recovery"]
    assert recovery["ok"] is True
    assert recovery["recovery_status"] == "healthy"
    assert recovery["source"] == "recovery"
    assert "waiting_for_cooldown" not in recovery["steps"]["model_testing"]
    assert recovery["steps"]["model_testing"]["waiting_for_cooldown_count"] == 60
    persisted = json.loads(store.documents[mm.DOCUMENT_KEY])
    assert persisted["recovery_due_at"] is None
    assert len(
        persisted["jobs"]["combined"]["last_result"]["steps"]["model_testing"]["waiting_for_cooldown"]
    ) == mm.MAX_STORED_WAITING
    assert "waiting_for_cooldown" not in persisted["last_recovery"]["steps"]["model_testing"]


@pytest.mark.asyncio
async def test_five_provider_wide_429_failures_escalate_backoff_and_recovery_resumes(
    env, monkeypatch
):
    store, clock = env
    statuses = [_status("openrouter")]
    error_step = ("error", [], {"http_status": 429, "retry_after": None})
    _setup_discovery(
        monkeypatch,
        statuses,
        probe_plans={"openrouter": [_status("openrouter")]},
        fetch_plans={
            "openrouter": [error_step] * 5 + [
                ("ok", _models("openrouter", ["model-a"]), None),
            ],
        },
    )
    pm = _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    pm.apply_fallback_settings(
        {"enabled": True, "failure_threshold": 5, "quarantine_seconds": 600}
    )
    test_calls = _install_fake_tester(monkeypatch, {("openrouter", "model-a"): "AVAILABLE"})
    service = mm.get_service()
    await service.update_job("model_testing", enabled=True)
    await service.update_job("combined", enabled=True)

    delays = [600, 1200, 2400, 4800, 9600]
    last_until = None
    for index, delay in enumerate(delays):
        if last_until is not None:
            clock["now"] = last_until + timedelta(seconds=1)
        result = await service.run_manual("model_refresh")
        provider = result["providers"][0]
        assert provider["provider"] == "openrouter"
        assert provider["error_class"] == "rate_limited"
        assert provider["http_status"] == 429
        block = service.snapshot()["provider_blocks"]["openrouter"]
        assert block["rate_limit_streak"] == index + 1
        last_until = clock["now"] + timedelta(seconds=delay)
        assert block["until"] == ISO(last_until)

    health = pm.provider_health_state("openrouter")
    assert health["state"] == "quarantined"
    assert health["quarantine_remaining_s"] == 9600.0
    snapshot = service.snapshot()
    assert snapshot["recovery_due_at"] == ISO(last_until)
    assert test_calls == []

    clock["now"] = last_until - timedelta(seconds=1)
    assert await service.take_due(clock["now"]) == []
    assert test_calls == []

    clock["now"] = last_until + timedelta(seconds=1)
    actions = await service.take_due(clock["now"])
    assert [action["kind"] for action in actions] == ["recovery"]
    assert actions[0]["providers"] == ["openrouter"]
    await service.execute_actions(actions)

    assert test_calls == [("openrouter", "model-a")]
    assert pm.provider_health_state("openrouter")["state"] == "healthy"
    after = service.snapshot()
    assert after["recovery_due_at"] is None
    assert after["last_recovery"]["ok"] is True
    assert after["last_recovery"]["recovery_status"] == "healthy"
    assert "openrouter" not in after["provider_blocks"]
    assert "waiting_for_cooldown" not in after["last_recovery"]["steps"]["model_testing"]
    persisted = json.loads(store.documents[mm.DOCUMENT_KEY])
    assert "catalogs" not in persisted
    assert "waiting_for_cooldown" not in persisted["last_recovery"]["steps"]["model_testing"]


# ── stored maintenance compaction ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_stored_refresh_and_testing_compact_lists_without_changing_live_results(
    env, monkeypatch
):
    store, clock = env
    provider_names = [f"p{index:02d}" for index in range(24)]
    statuses = [_status(name) for name in provider_names]
    fetch_plans = {
        name: [("ok", _models(name, [f"{name}-model-{j}" for j in range(10)]), None)]
        for name in provider_names
    }
    probe_plans = {name: [_status(name)] for name in provider_names}
    _setup_discovery(
        monkeypatch, statuses, fetch_plans=fetch_plans, probe_plans=probe_plans
    )
    _manager(
        monkeypatch,
        *[(name, {"default_model": "primary"}) for name in provider_names],
    )
    service = mm.get_service()
    await service.ensure_loaded()
    until = ISO(clock["now"] + timedelta(seconds=600))
    async with service._lock:
        service._state["provider_blocks"]["p23"] = {
            "kind": "waiting",
            "reason": "rate_limited",
            "until": until,
            "recorded_at": ISO(clock["now"]),
        }
    plan = {
        (name, f"{name}-model-{j}"): "AVAILABLE"
        for name in provider_names[:-1]
        for j in range(10)
    }
    plan[("p00", "p00-model-0")] = {"status": "RATE_LIMITED", "retry_after": 60}
    _install_fake_tester(monkeypatch, plan)
    await service.update_job("model_testing", enabled=True)

    refresh = await service.run_manual("model_refresh")
    stored_refresh = service.snapshot()["jobs"]["model_refresh"]["last_result"]
    live_provider = {p["provider"]: p for p in refresh["providers"]}["p00"]
    stored_provider = {p["provider"]: p for p in stored_refresh["providers"]}["p00"]
    assert live_provider["added"] == [f"p00-model-{j}" for j in range(10)]
    assert all(field not in stored_provider for field in mm._REFRESH_CHANGE_FIELDS)
    assert stored_provider["status"] == live_provider["status"]
    assert stored_provider["recovery_status"] == live_provider["recovery_status"]
    assert stored_refresh["summary"] == refresh["summary"]
    assert stored_refresh["added"] == refresh["added"]
    assert stored_refresh["recovered"] == refresh["recovered"]
    live_skipped = refresh["skipped_providers"][0]
    stored_skipped = stored_refresh["skipped_providers"][0]
    assert live_skipped["display_name"] and live_skipped["skipped"] is True
    assert "display_name" not in stored_skipped
    assert "skipped" not in stored_skipped
    assert stored_skipped["provider"] == "p23"
    assert stored_skipped["reason"] == "rate_limited"
    assert stored_skipped["recovery_status"] == live_skipped["recovery_status"]
    assert stored_skipped["until"] == live_skipped["until"]

    testing = await service.run_manual("model_testing")
    stored_testing = service.snapshot()["jobs"]["model_testing"]["last_result"]
    assert "summary" not in stored_testing
    assert stored_testing["passed"] == testing["passed"]
    assert stored_testing["failed"] == testing["failed"]
    assert stored_testing["recovery_status"] == testing["recovery_status"]
    assert stored_testing["partial_failures"] == testing["partial_failures"]
    assert stored_testing["partial_failures"]
    live_test_provider = testing["providers"][0]
    stored_test_provider = stored_testing["providers"][0]
    assert "display_name" in live_test_provider
    assert set(stored_test_provider) <= {"provider", "status", "validated"}
    assert stored_test_provider["provider"] == live_test_provider["provider"]
    live_test_skipped = testing["skipped_providers"][0]
    stored_test_skipped = stored_testing["skipped_providers"][0]
    assert stored_test_skipped["provider"] == live_test_skipped["provider"] == "p23"
    assert stored_test_skipped["reason"] == live_test_skipped["reason"] == "rate_limited"
    assert stored_test_skipped["until"] == live_test_skipped["until"]
    assert "display_name" not in stored_test_skipped
    assert "waiting" not in stored_test_skipped
    # Cooldown state and recovery decisions are unchanged.
    snapshot = service.snapshot()
    assert snapshot["provider_blocks"]["p23"]["until"] == until
    assert "p00-model-0" in snapshot["model_waits"]["p00"]
    assert snapshot["recovery_due_at"] is not None

    from backend.bot.handlers import ai as ai_handler

    refresh_ui = ai_handler._maint_result_lines("model_refresh", stored_refresh, limit=20)
    # The existing UI treats a non-zero top-level ``skipped`` count as a
    # one-line skipped job; render the normal detailed view as well to prove
    # compaction preserves every field it reads.
    detailed_testing = {**stored_testing, "skipped": 0}
    testing_ui = ai_handler._maint_result_lines("model_testing", detailed_testing, limit=20)
    assert any("Discovered" in line and "added" in line for line in refresh_ui)
    assert any("Providers failed" in line and "skipped 1" in line for line in refresh_ui)
    assert any(
        "Discovered" in line and f"passed {testing['passed']}" in line
        for line in testing_ui
    )
    assert any(f"failed {testing['failed']}" in line for line in testing_ui)
    assert any("Recovery ·" in line for line in testing_ui)
    assert any("Waiting for cooldown" in line for line in testing_ui)

    update = await service.run_manual("provider_update")
    stored_update = service.snapshot()["jobs"]["provider_update"]["last_result"]
    assert stored_update["providers"] == update["providers"]
    assert any(entry.get("display_name") for entry in stored_update["providers"])

    writes_before = len(store.writes)
    await service._persist_locked()
    assert len(store.writes) == writes_before


@pytest.mark.asyncio
async def test_legacy_refresh_and_testing_snapshots_compact_on_load_without_write(env):
    store, clock = env
    now = clock["now"]
    until = ISO(now + timedelta(seconds=600))
    legacy_state = mm.default_state("UTC")
    legacy_state["updated_at"] = ISO(now)
    legacy_state["jobs"]["model_refresh"]["last_result"] = {
        "ok": True,
        "partial": True,
        "summary": {
            "providers_checked": 1,
            "providers_skipped": 1,
            "providers_failed": 0,
            "discovered": 2,
            "added": 2,
            "removed": 0,
            "returned": 0,
            "metadata_changed": 0,
        },
        "providers": [
            {
                "provider": "openrouter",
                "display_name": "OpenRouter",
                "status": "ok",
                "ok": True,
                "discovered": 2,
                "added": ["model-a", "model-b"],
                "removed": [],
                "returned": [],
                "metadata_changed": [],
                "recovered": False,
                "recovery_status": "healthy",
            }
        ],
        "added": ["openrouter:model-a", "openrouter:model-b"],
        "removed": [],
        "returned": [],
        "metadata_changed": [],
        "skipped_providers": [
            {
                "provider": "cohere",
                "display_name": "Cohere",
                "status": "skipped",
                "ok": False,
                "skipped": True,
                "reason": "rate_limited",
                "kind": "waiting",
                "waiting": True,
                "until": until,
                "discovered": 0,
                "recovery_status": "waiting_cooldown",
            }
        ],
        "recovered": [],
    }
    legacy_state["jobs"]["model_testing"]["last_result"] = {
        "ok": True,
        "discovered": 2,
        "tested": 2,
        "passed": 2,
        "failed": 0,
        "skipped": 1,
        "recovery_status": "healthy",
        "providers": [
            {
                "provider": "openrouter",
                "display_name": "OpenRouter",
                "status": "available",
                "validated": True,
            }
        ],
        "skipped_providers": [
            {
                "provider": "cohere",
                "display_name": "Cohere",
                "status": "skipped",
                "ok": False,
                "skipped": True,
                "reason": "rate_limited",
                "kind": "waiting",
                "until": until,
            }
        ],
        "partial_failures": [],
        "waiting_for_cooldown": [
            {"provider": "cohere", "model": "*", "until": until, "reason": "rate_limited"}
        ],
        "summary": {
            "discovered": 2,
            "tested": 2,
            "passed": 2,
            "failed": 0,
            "skipped": 1,
            "recovery_status": "healthy",
        },
    }
    store.documents[mm.DOCUMENT_KEY] = json.dumps(
        legacy_state, separators=(",", ":"), sort_keys=True
    )

    await mm.load()
    assert store.writes == []
    snapshot = mm.get_service().snapshot()
    stored_refresh = snapshot["jobs"]["model_refresh"]["last_result"]
    stored_testing = snapshot["jobs"]["model_testing"]["last_result"]
    assert stored_refresh["summary"]["added"] == 2
    assert stored_refresh["added"] == ["openrouter:model-a", "openrouter:model-b"]
    assert "added" not in stored_refresh["providers"][0]
    assert stored_refresh["providers"][0]["recovery_status"] == "healthy"
    assert stored_refresh["skipped_providers"][0]["reason"] == "rate_limited"
    assert "display_name" not in stored_refresh["skipped_providers"][0]
    assert stored_refresh["skipped_providers"][0]["recovery_status"] == "waiting_cooldown"
    assert "summary" not in stored_testing
    assert stored_testing["providers"] == [
        {"provider": "openrouter", "status": "available", "validated": True}
    ]
    assert stored_testing["skipped_providers"][0]["provider"] == "cohere"
    assert stored_testing["waiting_for_cooldown"] == [
        {"provider": "cohere", "model": "*", "until": until, "reason": "rate_limited"}
    ]
    await mm.get_service()._persist_locked()
    assert store.writes == []

    # Malformed legacy field types normalize without raising.
    malformed = mm._compact_result_for_storage(
        {
            "providers": "legacy-bad-shape",
            "skipped_providers": ["not-a-dict", {"provider": "cohere"}],
            "partial_failures": [None],
            "summary": ["bad"],
        },
        "model_testing",
    )
    assert malformed["providers"] == []
    assert malformed["skipped_providers"] == [{"provider": "cohere"}]


@pytest.mark.asyncio
async def test_combined_stored_steps_compact_refresh_and_testing_without_mutation(env):
    service = mm.get_service()
    await service.ensure_loaded()
    result = {
        "ok": True,
        "steps": {
            "provider_update": {
                "ok": True,
                "providers": [
                    {"provider": "openrouter", "display_name": "OpenRouter", "status": "available"}
                ],
            },
            "model_refresh": {
                "ok": True,
                "summary": {"added": 1},
                "providers": [
                    {
                        "provider": "openrouter",
                        "display_name": "OpenRouter",
                        "status": "ok",
                        "added": ["model-a"],
                        "removed": [],
                        "returned": [],
                        "metadata_changed": [],
                    }
                ],
                "added": ["openrouter:model-a"],
                "skipped_providers": [],
            },
            "model_testing": {
                "ok": True,
                "passed": 1,
                "providers": [
                    {
                        "provider": "openrouter",
                        "display_name": "OpenRouter",
                        "status": "available",
                        "validated": True,
                    }
                ],
                "summary": {"passed": 1},
                "skipped_providers": [],
            },
        },
    }
    await service._record_job_result(
        "combined",
        result,
        mm._now(),
        consumed=["provider_update", "model_refresh", "model_testing"],
    )
    assert result["steps"]["model_refresh"]["providers"][0]["added"] == ["model-a"]
    assert "summary" in result["steps"]["model_testing"]
    snapshot = service.snapshot()
    combined = snapshot["jobs"]["combined"]["last_result"]
    assert "added" not in combined["steps"]["model_refresh"]["providers"][0]
    assert "summary" not in combined["steps"]["model_testing"]
    assert combined["steps"]["provider_update"]["providers"][0]["display_name"] == "OpenRouter"
    stored_refresh = snapshot["jobs"]["model_refresh"]["last_result"]
    assert "added" not in stored_refresh["providers"][0]
    assert stored_refresh["added"] == ["openrouter:model-a"]
    stored_testing = snapshot["jobs"]["model_testing"]["last_result"]
    assert "summary" not in stored_testing
    assert stored_testing["providers"] == [
        {"provider": "openrouter", "status": "available", "validated": True}
    ]


# ── provider /models request-count regressions (WS2) ────────────────────────


def _install_http_double(monkeypatch, responder):
    import httpx as httpx_module

    calls: list[str] = []
    real_client = httpx_module.AsyncClient

    async def handler(request):
        calls.append(f"{request.method} {request.url.path}")
        result = responder(request)
        return result

    def factory(*args, **kwargs):
        kwargs.pop("transport", None)
        return real_client(transport=httpx_module.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx_module, "AsyncClient", factory)
    return calls


async def _ws2_service(env, monkeypatch, responder):
    _store, clock = env
    monkeypatch.setenv("OPENROUTER_API_KEY", "secret-test-key")
    monkeypatch.setenv("OPENROUTER_BASE_URL", "https://api.example.invalid")
    monkeypatch.setattr(
        discovery, "scan_provider_configs", lambda: [_status("openrouter")]
    )
    calls = _install_http_double(monkeypatch, responder)
    pm = _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    pm.apply_fallback_settings(
        {"enabled": True, "failure_threshold": 5, "quarantine_seconds": 600}
    )
    service = mm.get_service()

    async def fake_testing(**_kwargs):
        return {
            "ok": True,
            "passed": 1,
            "failed": 0,
            "skipped": 0,
            "partial": False,
            "recovery_status": "healthy",
        }

    monkeypatch.setattr(service, "_do_model_testing", fake_testing)
    model_discovery.clear_cache()
    await service.ensure_loaded()
    return service, pm, calls, clock


@pytest.mark.asyncio
async def test_combined_success_keeps_probe_and_fetch_as_two_requests(env, monkeypatch):
    def responder(request):
        return httpx.Response(
            200,
            json={"data": [{"id": "model-a", "context_length": 4096}]},
            request=request,
        )

    service, pm, calls, _clock = await _ws2_service(env, monkeypatch, responder)
    result = await service.run_manual("combined")
    assert calls == ["GET /models", "GET /models"]
    probe = result["steps"]["provider_update"]["providers"][0]
    assert probe["status"] == "available" and probe["validated"] is True
    refresh = result["steps"]["model_refresh"]
    assert refresh["providers"][0]["status"] == "ok"
    assert refresh["providers"][0]["added"] == ["model-a"]
    assert refresh["summary"]["providers_failed"] == 0
    assert pm.provider_health_state("openrouter")["state"] == "healthy"
    stored = service.snapshot()["jobs"]["combined"]["last_result"]["steps"]["model_refresh"]
    assert "added" not in stored["providers"][0]
    assert stored["added"] == ["openrouter:model-a"]


@pytest.mark.asyncio
async def test_combined_429_is_not_false_success_and_records_cooldown(env, monkeypatch):
    def responder(request):
        return httpx.Response(
            429,
            headers={"retry-after": "120"},
            json={"error": "rate limited"},
            request=request,
        )

    service, pm, calls, clock = await _ws2_service(env, monkeypatch, responder)
    result = await service.run_manual("combined")
    assert calls == ["GET /models"], "a confirmed probe 429 must not trigger a second /models request"
    probe = result["steps"]["provider_update"]["providers"][0]
    assert probe["status"] == "available" and probe["validated"] is False
    refresh_provider = result["steps"]["model_refresh"]["providers"][0]
    assert refresh_provider["ok"] is False
    assert refresh_provider["error_class"] == "rate_limited"
    assert refresh_provider["reason"] == "rate_limited"
    assert refresh_provider["http_status"] == 429
    assert refresh_provider["retry_after"] == 120
    block = service.snapshot()["provider_blocks"]["openrouter"]
    assert block["kind"] == "rate_limited"
    assert block["rate_limit_streak"] == 1
    assert block["until"] == ISO(clock["now"] + timedelta(minutes=10))
    assert pm.provider_health_state("openrouter")["available"] is False


@pytest.mark.asyncio
async def test_probe_429_makes_no_second_models_request_and_preserves_lkg(env, monkeypatch):
    state = {"rate_limited": False}

    def responder(request):
        if state["rate_limited"]:
            return httpx.Response(
                429,
                headers={"retry-after": "120"},
                json={"error": "rate limited"},
                request=request,
            )
        return httpx.Response(
            200,
            json={"data": [{"id": "model-a", "context_length": 4096}]},
            request=request,
        )

    service, pm, calls, clock = await _ws2_service(env, monkeypatch, responder)
    first = await service.run_manual("combined")
    assert calls == ["GET /models", "GET /models"]
    assert service.snapshot()["catalogs"]["openrouter"]["models"] == ["model-a"]

    state["rate_limited"] = True
    second = await service.run_manual("combined")
    assert calls == ["GET /models"] * 3, "only the probe ran; the refresh reused its 429"
    probe = second["steps"]["provider_update"]["providers"][0]
    assert probe["status"] == "available" and probe["validated"] is False
    refresh_provider = second["steps"]["model_refresh"]["providers"][0]
    assert refresh_provider["error_class"] == "rate_limited"
    assert refresh_provider["http_status"] == 429
    assert refresh_provider["retry_after"] == 120
    assert refresh_provider["preserved_last_known_good"] is True
    assert service.snapshot()["catalogs"]["openrouter"]["models"] == ["model-a"]
    block = service.snapshot()["provider_blocks"]["openrouter"]
    assert block["kind"] == "rate_limited"
    assert block["rate_limit_streak"] == 1
    assert block["until"] == ISO(clock["now"] + timedelta(minutes=10))
    assert pm.provider_health_state("openrouter")["available"] is False

    skipped = await service.run_manual("model_refresh")
    assert skipped["providers"][0]["status"] == "skipped"
    assert calls == ["GET /models"] * 3


@pytest.mark.asyncio
async def test_automatic_recovery_auth_failure_makes_only_the_probe_request(env, monkeypatch):
    def responder(request):
        return httpx.Response(401, json={"error": "bad key"}, request=request)

    service, pm, calls, clock = await _ws2_service(env, monkeypatch, responder)
    await _force_due(service, "combined")
    actions = await service.take_due(clock["now"])
    assert [action["kind"] for action in actions] == ["combined"]
    await service.execute_actions(actions)
    assert calls == ["GET /models"]
    snapshot = service.snapshot()
    combined = snapshot["jobs"]["combined"]["last_result"]
    probe = combined["steps"]["provider_update"]["providers"][0]
    assert probe["status"] == "invalid" and probe["validated"] is False
    refresh = combined["steps"]["model_refresh"]
    assert refresh["skipped_providers"][0]["reason"] == "auth_failed"
    assert refresh["summary"]["providers_checked"] == 0
    assert pm.provider_health_state("openrouter")["state"] == "disabled"
    assert snapshot["provider_blocks"]["openrouter"]["kind"] == "auth"


@pytest.mark.asyncio
async def test_combined_timeout_probe_unverified_and_refresh_temporary_failure(env, monkeypatch):
    def responder(request):
        raise httpx.ReadTimeout("timed out", request=request)

    service, _pm, calls, clock = await _ws2_service(env, monkeypatch, responder)
    result = await service.run_manual("combined")
    assert calls == ["GET /models", "GET /models"]
    probe = result["steps"]["provider_update"]["providers"][0]
    assert probe["status"] == "available" and probe["validated"] is False
    refresh_provider = result["steps"]["model_refresh"]["providers"][0]
    assert refresh_provider["ok"] is False
    assert refresh_provider["error_class"] == "temporary"
    assert refresh_provider["reason"] == "discovery_failed"
    assert refresh_provider["http_status"] is None
    block = service.snapshot()["provider_blocks"]["openrouter"]
    assert block["kind"] == "temporary"
    assert "rate_limit_streak" not in block
    assert block["until"] == ISO(clock["now"] + timedelta(seconds=60))


@pytest.mark.asyncio
async def test_provider_429_backoff_blocks_requests_then_recovery_resumes(env, monkeypatch):
    attempts = {"count": 0}

    def responder(request):
        attempts["count"] += 1
        if attempts["count"] <= 5:
            return httpx.Response(429, json={"error": "rate limited"}, request=request)
        return httpx.Response(
            200,
            json={"data": [{"id": "model-a", "context_length": 4096}]},
            request=request,
        )

    service, pm, calls, clock = await _ws2_service(env, monkeypatch, responder)
    await service.update_job("model_testing", enabled=True)
    delays = [600, 1200, 2400, 4800, 9600]
    last_until = None
    for index, delay in enumerate(delays):
        if last_until is not None:
            clock["now"] = last_until + timedelta(seconds=1)
        result = await service.run_manual("combined")
        provider = result["steps"]["model_refresh"]["providers"][0]
        assert provider["error_class"] == "rate_limited"
        block = service.snapshot()["provider_blocks"]["openrouter"]
        assert block["rate_limit_streak"] == index + 1
        last_until = clock["now"] + timedelta(seconds=delay)
        assert block["until"] == ISO(last_until)
    assert calls == ["GET /models"] * 5
    health = pm.provider_health_state("openrouter")
    assert health["state"] == "quarantined"
    assert health["quarantine_remaining_s"] == 9600.0

    # Same-time retry is blocked by the persisted backoff; later expiry still
    # obeys the ProviderManager quarantine without any request.
    result = await service.run_manual("combined")
    assert result["steps"]["model_refresh"]["providers"][0]["skipped"] is True
    assert calls == ["GET /models"] * 5
    clock["now"] = last_until - timedelta(seconds=1)
    result = await service.run_manual("combined")
    assert result["steps"]["model_refresh"]["providers"][0]["skipped"] is True
    assert calls == ["GET /models"] * 5

    clock["now"] = last_until + timedelta(seconds=1)
    actions = await service.take_due(clock["now"])
    assert [action["kind"] for action in actions] == ["recovery"]
    assert actions[0]["providers"] == ["openrouter"]
    await service.execute_actions(actions)
    assert calls == ["GET /models"] * 7
    assert pm.provider_health_state("openrouter")["state"] == "healthy"
    after = service.snapshot()
    assert after["last_recovery"]["ok"] is True
    assert after["last_recovery"]["recovery_status"] == "healthy"


@pytest.mark.asyncio
async def test_provider_429_backoff_caps_at_six_hours_and_survives_restart(env, monkeypatch):
    def responder(request):
        return httpx.Response(429, json={"error": "rate limited"}, request=request)

    store, clock = env
    service, pm, calls, clock = await _ws2_service(env, monkeypatch, responder)
    delays = [600, 1200, 2400, 4800, 9600, 21600, 21600]
    last_until = None
    for index, delay in enumerate(delays):
        if last_until is not None:
            clock["now"] = last_until + timedelta(seconds=1)
        result = await service.run_manual("model_refresh")
        assert result["providers"][0]["error_class"] == "rate_limited"
        block = service.snapshot()["provider_blocks"]["openrouter"]
        assert block["rate_limit_streak"] == min(index + 1, mm.MAX_PROVIDER_RATE_LIMIT_STREAK)
        last_until = clock["now"] + timedelta(seconds=delay)
        assert block["until"] == ISO(last_until)
        if index == 5:
            persisted = copy.deepcopy(block)
            persisted_until = last_until
            mm.reset_for_tests()
            pm._health.mark_healthy("openrouter")
            assert pm.provider_health_state("openrouter")["state"] == "healthy"
            await mm.load()
            service = mm.get_service()
            assert service.snapshot()["provider_blocks"]["openrouter"] == persisted
            restored = pm.provider_health_state("openrouter")
            assert restored["available"] is False
            assert max(
                restored["cooldown_remaining_s"],
                restored["quarantine_remaining_s"],
            ) == 21600.0
            calls_before = len(calls)
            clock["now"] = persisted_until - timedelta(seconds=1)
            skipped = await service.run_manual("model_refresh")
            assert skipped["providers"][0]["status"] == "skipped"
            assert len(calls) == calls_before
    assert calls == ["GET /models"] * 7
    assert service.snapshot()["provider_blocks"]["openrouter"]["rate_limit_streak"] == 7


@pytest.mark.asyncio
async def test_provider_429_backoff_honors_retry_after_lower_bound_and_resets(env, monkeypatch):
    responses = [
        httpx.Response(429, headers={"retry-after": "1800"}, json={"error": "rate limited"}),
        httpx.Response(429, headers={"retry-after": "60"}, json={"error": "rate limited"}),
        httpx.Response(200, json={"data": [{"id": "model-a", "context_length": 4096}]}),
        httpx.Response(200, json={"data": [{"id": "model-a", "context_length": 4096}]}),
    ]

    def responder(request):
        response = responses.pop(0)
        response.request = request
        return response

    service, pm, calls, clock = await _ws2_service(env, monkeypatch, responder)
    first = await service.run_manual("model_refresh")
    assert first["providers"][0]["retry_after"] == 1800
    block = service.snapshot()["provider_blocks"]["openrouter"]
    assert block["rate_limit_streak"] == 1
    assert block["until"] == ISO(clock["now"] + timedelta(seconds=1800))

    clock["now"] += timedelta(seconds=1799)
    skipped = await service.run_manual("model_refresh")
    assert skipped["providers"][0]["status"] == "skipped"
    assert calls == ["GET /models"]

    clock["now"] += timedelta(seconds=2)
    second = await service.run_manual("model_refresh")
    assert second["providers"][0]["retry_after"] == 60
    block = service.snapshot()["provider_blocks"]["openrouter"]
    assert block["rate_limit_streak"] == 2
    assert block["until"] == ISO(clock["now"] + timedelta(seconds=1200))

    clock["now"] += timedelta(seconds=1201)
    recovered = await service.run_manual("combined")
    assert recovered["ok"] is True
    assert "openrouter" not in service.snapshot()["provider_blocks"]
    assert pm.provider_health_state("openrouter")["state"] == "healthy"
    assert calls == ["GET /models"] * 4


@pytest.mark.asyncio
async def test_provider_429_streak_resets_on_credential_change(env, monkeypatch):
    def responder(request):
        return httpx.Response(
            200,
            json={"data": [{"id": "model-a", "context_length": 4096}]},
            request=request,
        )

    service, pm, calls, clock = await _ws2_service(env, monkeypatch, responder)
    async with service._lock:
        service._state["provider_blocks"]["openrouter"] = {
            "kind": "rate_limited",
            "reason": "rate_limited",
            "recorded_at": ISO(clock["now"]),
            "until": ISO(clock["now"] + timedelta(hours=2)),
            "rate_limit_streak": 5,
            "credential": "old-fingerprint",
        }
    result = await service.run_manual("provider_update")
    assert result["providers"][0]["validated"] is True
    assert "openrouter" not in service.snapshot()["provider_blocks"]
    assert service.snapshot()["testing_policy"]["validation_pending"]["openrouter"]["reason"] == "credential_changed"
    assert calls == ["GET /models"]
    assert pm.provider_health_state("openrouter")["state"] == "healthy"


@pytest.mark.asyncio
async def test_legacy_rate_limit_block_without_streak_is_readable_and_continues(env, monkeypatch):
    def responder(request):
        return httpx.Response(429, json={"error": "rate limited"}, request=request)

    store, clock = env
    service, pm, calls, clock = await _ws2_service(env, monkeypatch, responder)
    legacy_block = {
        "kind": "rate_limited",
        "reason": "rate_limited",
        "recorded_at": ISO(clock["now"]),
        "until": ISO(clock["now"] + timedelta(minutes=5)),
    }
    legacy_state = mm.default_state("UTC")
    legacy_state["updated_at"] = ISO(clock["now"])
    legacy_state["provider_blocks"]["openrouter"] = copy.deepcopy(legacy_block)
    store.documents[mm.DOCUMENT_KEY] = json.dumps(
        legacy_state, separators=(",", ":"), sort_keys=True
    )
    mm.reset_for_tests()
    await mm.load()
    service = mm.get_service()
    assert service.snapshot()["provider_blocks"]["openrouter"] == legacy_block

    clock["now"] += timedelta(minutes=5, seconds=1)
    result = await service.run_manual("model_refresh")
    assert result["providers"][0]["error_class"] == "rate_limited"
    block = service.snapshot()["provider_blocks"]["openrouter"]
    assert block["rate_limit_streak"] == 2
    assert block["until"] == ISO(clock["now"] + timedelta(minutes=20))
    assert calls == ["GET /models"]


@pytest.mark.asyncio
async def test_403_probe_failure_keeps_existing_auth_behavior(env, monkeypatch):
    def responder(request):
        return httpx.Response(403, json={"error": "forbidden"}, request=request)

    service, pm, calls, clock = await _ws2_service(env, monkeypatch, responder)
    await _force_due(service, "combined")
    actions = await service.take_due(clock["now"])
    assert [action["kind"] for action in actions] == ["combined"]
    await service.execute_actions(actions)
    snapshot = service.snapshot()
    combined = snapshot["jobs"]["combined"]["last_result"]
    probe = combined["steps"]["provider_update"]["providers"][0]
    assert probe["status"] == "invalid" and probe["validated"] is False
    assert calls == ["GET /models"]
    block = snapshot["provider_blocks"]["openrouter"]
    assert block["kind"] == "auth"
    assert "until" not in block
    assert "rate_limit_streak" not in block
    assert snapshot["recovery_due_at"] is None
    assert pm.provider_health_state("openrouter")["state"] == "disabled"


# ── conservative model testing and recovery policy ───────────────────────────


async def _due_testing(service, clock, when=None):
    await service.update_job("model_testing", enabled=True)
    async with service._lock:
        service._state["jobs"]["model_testing"]["next_execution_at"] = ISO(
            when or clock["now"]
        )


@pytest.mark.asyncio
async def test_multiple_recovery_calls_cannot_bypass_global_sixty_minute_gate(
    env, monkeypatch
):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a", "model-b", "model-c"]), None),
            ],
        },
    )
    _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    test_calls = _install_fake_tester(
        monkeypatch,
        {
            ("openrouter", "model-a"): "AVAILABLE",
            ("openrouter", "model-b"): "AVAILABLE",
            ("openrouter", "model-c"): "AVAILABLE",
        },
    )
    service = mm.get_service()
    await service.update_job("model_testing", enabled=True)
    await service.run_manual("model_refresh")
    async with service._lock:
        service._state["model_waits"]["openrouter"] = {
            "model-a": {
                "until": ISO(clock["now"] - timedelta(seconds=1)),
                "reason": "rate_limited",
            }
        }
        service._state["recovery_due_at"] = ISO(clock["now"] - timedelta(seconds=1))

    first = await service.take_due(clock["now"])
    assert [a["kind"] for a in first] == ["recovery"]
    await service.execute_actions(first)
    assert test_calls == [("openrouter", "model-a")]
    gate_at = clock["now"] + timedelta(seconds=mm.SCHEDULED_TEST_MIN_INTERVAL_SECONDS)
    assert service.snapshot()["testing_policy"]["last_automatic_sweep_at"] == ISO(
        clock["now"]
    )

    # A second Recovery due inside the gate is deferred, not executed.
    async with service._lock:
        service._state["model_waits"]["openrouter"] = {
            "model-b": {
                "until": ISO(clock["now"] - timedelta(seconds=1)),
                "reason": "rate_limited",
            }
        }
        service._state["recovery_due_at"] = ISO(clock["now"] - timedelta(seconds=1))
    for _ in range(3):
        assert await service.take_due(clock["now"]) == []
        assert test_calls == [("openrouter", "model-a")]
    assert service.snapshot()["recovery_due_at"] == ISO(gate_at)

    # Only after the 60-minute gate opens does Recovery test model-b.
    clock["now"] = gate_at
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["recovery"]
    await service.execute_actions(actions)
    assert test_calls == [("openrouter", "model-a"), ("openrouter", "model-b")]


@pytest.mark.asyncio
async def test_restart_reload_preserves_global_test_gate(env, monkeypatch):
    store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [("ok", _models("openrouter", ["model-a", "model-b"]), None)],
        },
    )
    _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    test_calls = _install_fake_tester(
        monkeypatch,
        {
            ("openrouter", "model-a"): "AVAILABLE",
            ("openrouter", "model-b"): "AVAILABLE",
        },
    )
    service = mm.get_service()
    await service.run_manual("model_refresh")
    await _due_testing(service, clock)
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["model_testing"]
    await service.execute_actions(actions)
    assert len(test_calls) == 2
    assert service.snapshot()["testing_policy"]["last_automatic_sweep_at"] == ISO(
        clock["now"]
    )

    mm.reset_for_tests()
    await mm.load()
    service = mm.get_service()
    assert service.snapshot()["testing_policy"]["last_automatic_sweep_at"] == ISO(
        clock["now"]
    )
    clock["now"] += timedelta(minutes=10)
    async with service._lock:
        service._state["jobs"]["model_testing"]["next_execution_at"] = ISO(
            clock["now"]
        )
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["model_testing"]
    await service.execute_actions(actions)
    assert len(test_calls) == 2
    result = service.snapshot()["jobs"]["model_testing"]["last_result"]
    assert result["skipped_gate"] is True
    assert result["reason"] == "global_test_gate"
    assert store.writes  # the persisted gate survived the reload


@pytest.mark.asyncio
async def test_healthy_model_not_retested_before_ttl_expires(env, monkeypatch):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [("ok", _models("openrouter", ["model-a", "model-b"]), None)],
        },
    )
    _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    test_calls = _install_fake_tester(
        monkeypatch,
        {
            ("openrouter", "model-a"): "AVAILABLE",
            ("openrouter", "model-b"): "AVAILABLE",
        },
    )
    service = mm.get_service()
    await service.run_manual("model_refresh")
    await _due_testing(service, clock)
    actions = await service.take_due(clock["now"])
    await service.execute_actions(actions)
    assert len(test_calls) == 2
    health = service.snapshot()["testing_policy"]["models"]["openrouter"]
    assert health["model-a"]["status"] == "AVAILABLE"
    assert health["model-a"]["expires_at"] == ISO(
        clock["now"] + timedelta(seconds=mm.MODEL_SUCCESS_TTL_SECONDS)
    )

    # An hour later the gate is open, but fresh models stay out of the queue.
    clock["now"] += timedelta(hours=1)
    async with service._lock:
        service._state["jobs"]["model_testing"]["next_execution_at"] = ISO(
            clock["now"]
        )
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["model_testing"]
    await service.execute_actions(actions)
    assert len(test_calls) == 2
    assert service.snapshot()["jobs"]["model_testing"]["last_result"][
        "skipped_no_eligible"
    ] is True

    # Once the 24h TTL expires, the models re-enter the bounded queue.
    clock["now"] += timedelta(seconds=mm.MODEL_SUCCESS_TTL_SECONDS)
    async with service._lock:
        service._state["jobs"]["model_testing"]["next_execution_at"] = ISO(
            clock["now"]
        )
    actions = await service.take_due(clock["now"])
    await service.execute_actions(actions)
    assert len(test_calls) == 4


@pytest.mark.asyncio
async def test_bounded_rotation_enforces_sweep_and_provider_limits(env, monkeypatch):
    _store, clock = env
    names = [f"p{i}" for i in range(6)]
    statuses = [_status(name) for name in names]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            name: [("ok", _models(name, ["m1", "m2"]), None)] for name in names
        },
    )
    _manager(monkeypatch, *[(name, {"default_model": "primary"}) for name in names])
    test_calls = _install_fake_tester(
        monkeypatch,
        {
            (name, model): "AVAILABLE"
            for name in names
            for model in ("m1", "m2")
        },
    )
    service = mm.get_service()
    await service.run_manual("model_refresh")
    await _due_testing(service, clock)
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["model_testing"]
    await service.execute_actions(actions)
    first_sweep = list(test_calls)
    assert len(first_sweep) == mm.MAX_MODELS_PER_SCHEDULED_SWEEP == 10
    per_provider: dict[str, int] = {}
    for provider, _model in first_sweep:
        per_provider[provider] = per_provider.get(provider, 0) + 1
    assert max(per_provider.values()) <= mm.MAX_MODELS_PER_PROVIDER_PER_SWEEP == 2
    assert len(set(first_sweep)) == len(first_sweep)

    # The sixth provider was not starved: next sweep reaches it, and healthy
    # models from the first sweep are not retested before TTL expiry.
    clock["now"] += timedelta(hours=1)
    async with service._lock:
        service._state["jobs"]["model_testing"]["next_execution_at"] = ISO(
            clock["now"]
        )
    actions = await service.take_due(clock["now"])
    await service.execute_actions(actions)
    second_sweep = test_calls[len(first_sweep):]
    assert len(second_sweep) == 2
    # p4 and p5 had only one model each in the first 10-model sweep; the next
    # sweep rotates to their remaining models without starving either.
    assert {provider for provider, _m in second_sweep} == {"p4", "p5"}
    assert len(set(test_calls)) == 12


@pytest.mark.asyncio
async def test_repeated_model_failures_increase_backoff_and_unrelated_recovery_keeps_it(
    env, monkeypatch
):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [("ok", _models("openrouter", ["model-a", "model-b"]), None)],
        },
    )
    pm = _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    pm.apply_fallback_settings(
        {"enabled": True, "failure_threshold": 10, "quarantine_seconds": 600}
    )
    plan: dict[tuple[str, str], Any] = {
        ("openrouter", "model-a"): {"status": "RATE_LIMITED", "retry_after": 1},
        ("openrouter", "model-b"): "AVAILABLE",
    }
    test_calls = _install_fake_tester(monkeypatch, plan)
    service = mm.get_service()
    await service.update_job("model_testing", enabled=True)
    await service.run_manual("model_refresh")

    await service.run_manual("model_testing")
    health = service.snapshot()["testing_policy"]["models"]["openrouter"]
    assert health["model-a"]["failures"] == 1
    assert service.snapshot()["model_waits"]["openrouter"]["model-a"]["until"] == ISO(
        clock["now"] + timedelta(seconds=1)
    )

    clock["now"] += timedelta(seconds=2)
    await service.run_manual("model_testing")
    health = service.snapshot()["testing_policy"]["models"]["openrouter"]
    assert health["model-a"]["failures"] == 2
    expected_until = clock["now"] + timedelta(seconds=60)
    assert service.snapshot()["model_waits"]["openrouter"]["model-a"]["until"] == ISO(
        expected_until
    )
    assert health["model-a"]["retry_at"] == ISO(expected_until)

    # Unrelated model-only Recovery must not reset model-a's backoff.
    async with service._lock:
        service._state["model_waits"]["openrouter"]["model-b"] = {
            "until": ISO(clock["now"] - timedelta(seconds=1)),
            "reason": "rate_limited",
        }
        service._state["testing_policy"]["models"]["openrouter"]["model-b"] = {
            "status": "RATE_LIMITED",
            "last_tested_at": ISO(clock["now"] - timedelta(seconds=30)),
            "retry_at": ISO(clock["now"] - timedelta(seconds=1)),
            "failures": 1,
        }
        service._state["recovery_due_at"] = ISO(clock["now"] - timedelta(seconds=1))
    before = list(test_calls)
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["recovery"]
    await service.execute_actions(actions)
    assert test_calls[len(before):] == [("openrouter", "model-b")]
    health_after = service.snapshot()["testing_policy"]["models"]["openrouter"]
    assert health_after["model-a"]["failures"] == 2
    assert health_after["model-a"]["retry_at"] == ISO(expected_until)

    # A third failure increases the backoff again (120s).
    clock["now"] += timedelta(seconds=61)
    await service.run_manual("model_testing")
    health_after = service.snapshot()["testing_policy"]["models"]["openrouter"]
    assert health_after["model-a"]["failures"] == 3
    assert service.snapshot()["model_waits"]["openrouter"]["model-a"]["until"] == ISO(
        clock["now"] + timedelta(seconds=120)
    )
    assert service._model_failure_backoff(3) == 120.0
    assert service._model_failure_backoff(99) == mm.MODEL_FAILURE_BACKOFF_MAX_SECONDS
    normalized = mm._normalize_testing_policy(
        {"models": {"openrouter": {"model-a": {"status": "RATE_LIMITED", "failures": 999}}}}
    )
    assert normalized["models"]["openrouter"]["model-a"]["failures"] == (
        mm.MAX_MODEL_FAILURE_COUNT
    )


@pytest.mark.asyncio
async def test_provider_wide_rate_limit_stops_provider_and_sets_cooldown(
    env, monkeypatch
):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a", "model-b", "model-c"]), None),
            ],
        },
    )
    _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    test_calls = _install_fake_tester(
        monkeypatch,
        {
            ("openrouter", "model-a"): {
                "status": "RATE_LIMITED",
                "retry_after": 30,
                "rate_limit_scope": "provider",
            },
            ("openrouter", "model-b"): "AVAILABLE",
            ("openrouter", "model-c"): "AVAILABLE",
        },
    )
    service = mm.get_service()
    await service.run_manual("model_refresh")
    await _due_testing(service, clock)
    actions = await service.take_due(clock["now"])
    await service.execute_actions(actions)
    assert test_calls == [("openrouter", "model-a")]
    snapshot = service.snapshot()
    block = snapshot["provider_blocks"]["openrouter"]
    assert block["kind"] == "rate_limited"
    assert block["rate_limit_streak"] == 1
    assert block["until"] == ISO(clock["now"] + timedelta(minutes=10))
    health = snapshot["testing_policy"]["models"]["openrouter"]
    assert health["model-a"]["status"] == "RATE_LIMITED"
    assert health["model-a"]["failures"] == 1
    assert snapshot["jobs"]["model_testing"]["last_result"]["failed"] == 1

    # Manual testing may bypass the scheduled gate, but not provider limits.
    clock["now"] += timedelta(seconds=5)
    manual = await service.run_manual("model_testing")
    assert manual["skipped"] >= 1
    assert test_calls == [("openrouter", "model-a")]
    assert manual["skipped_providers"][0]["reason"] == "rate_limited"


@pytest.mark.asyncio
async def test_model_specific_rate_limit_does_not_block_healthy_sibling(
    env, monkeypatch
):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [("ok", _models("openrouter", ["model-a", "model-b"]), None)],
        },
    )
    pm = _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    test_calls = _install_fake_tester(
        monkeypatch,
        {
            ("openrouter", "model-a"): {
                "status": "RATE_LIMITED",
                "retry_after": 20,
                "rate_limit_scope": "model",
            },
            ("openrouter", "model-b"): "AVAILABLE",
        },
    )
    service = mm.get_service()
    await service.run_manual("model_refresh")
    await _due_testing(service, clock)
    actions = await service.take_due(clock["now"])
    await service.execute_actions(actions)
    assert test_calls == [("openrouter", "model-a"), ("openrouter", "model-b")]
    snapshot = service.snapshot()
    assert "openrouter" not in snapshot["provider_blocks"]
    assert snapshot["model_waits"]["openrouter"]["model-a"]["until"] == ISO(
        clock["now"] + timedelta(seconds=20)
    )
    assert snapshot["testing_policy"]["models"]["openrouter"]["model-b"]["status"] == "AVAILABLE"
    assert pm.get_model_candidates("openrouter") == ["model-b"]


@pytest.mark.asyncio
async def test_model_only_recovery_targets_due_pair_without_provider_refresh(
    env, monkeypatch
):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a", "model-b", "model-c"]), None),
            ],
        },
    )
    _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    test_calls = _install_fake_tester(
        monkeypatch,
        {
            ("openrouter", "model-a"): "AVAILABLE",
            ("openrouter", "model-b"): "AVAILABLE",
            ("openrouter", "model-c"): "AVAILABLE",
        },
    )
    service = mm.get_service()
    await service.run_manual("model_refresh")
    await service.update_job("combined", enabled=True)

    async def must_not_refresh(*_args, **_kwargs):
        raise AssertionError("model-only recovery must not run Provider Update/Model Refresh")

    monkeypatch.setattr(service, "_do_provider_update", must_not_refresh)
    monkeypatch.setattr(service, "_do_model_refresh", must_not_refresh)
    async with service._lock:
        service._state["model_waits"]["openrouter"] = {
            "model-a": {
                "until": ISO(clock["now"] - timedelta(seconds=1)),
                "reason": "rate_limited",
            }
        }
        service._state["recovery_due_at"] = ISO(clock["now"] - timedelta(seconds=1))
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["recovery"]
    await service.execute_actions(actions)
    assert test_calls == [("openrouter", "model-a")]
    snapshot = service.snapshot()
    assert snapshot["last_recovery"]["steps"]["provider_update"]["skipped"] is True
    assert snapshot["last_recovery"]["steps"]["model_refresh"]["skipped"] is True
    assert snapshot["last_recovery"]["steps"]["model_refresh"]["reason"] == "recovery_model_only"
    assert snapshot["last_recovery"]["steps"]["model_testing"]["passed"] == 1


@pytest.mark.asyncio
async def test_provider_recovery_remains_bounded_not_full_sweep(env, monkeypatch):
    _store, clock = env
    names = ["model-a", "model-b", "model-c", "model-d", "model-e"]
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        probe_plans={"openrouter": [_status("openrouter")]},
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", names), None),
                ("ok", _models("openrouter", names), None),
            ],
        },
    )
    _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    test_calls = _install_fake_tester(
        monkeypatch,
        {(provider, model): "AVAILABLE" for provider, model in [("openrouter", n) for n in names]},
    )
    service = mm.get_service()
    await service.run_manual("model_refresh")
    await service.update_job("model_testing", enabled=True)
    async with service._lock:
        service._state["provider_blocks"]["openrouter"] = {
            "kind": "quota",
            "reason": "quota_exhausted",
            "recorded_at": ISO(clock["now"] - timedelta(seconds=601)),
            "until": ISO(clock["now"] - timedelta(seconds=1)),
        }
        service._state["recovery_due_at"] = ISO(clock["now"] - timedelta(seconds=1))
    actions = await service.take_due(clock["now"])
    assert [a["kind"] for a in actions] == ["recovery"]
    await service.execute_actions(actions)
    assert len(test_calls) == mm.MAX_MODELS_PER_PROVIDER_PER_SWEEP == 2
    assert all(provider == "openrouter" for provider, _m in test_calls)
    snapshot = service.snapshot()
    assert "openrouter" not in snapshot["provider_blocks"]
    assert snapshot["last_recovery"]["ok"] is True


@pytest.mark.asyncio
async def test_manual_testing_bypasses_schedule_gate_and_records_manual_time(
    env, monkeypatch
):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [("ok", _models("openrouter", ["model-a", "model-b"]), None)],
        },
    )
    _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    test_calls = _install_fake_tester(
        monkeypatch,
        {
            ("openrouter", "model-a"): "AVAILABLE",
            ("openrouter", "model-b"): "AVAILABLE",
        },
    )
    service = mm.get_service()
    await service.run_manual("model_refresh")
    await _due_testing(service, clock)
    actions = await service.take_due(clock["now"])
    await service.execute_actions(actions)
    assert len(test_calls) == 2
    gate_at = service.snapshot()["testing_policy"]["last_automatic_sweep_at"]

    clock["now"] += timedelta(minutes=10)
    async with service._lock:
        service._state["jobs"]["model_testing"]["next_execution_at"] = ISO(
            clock["now"]
        )
    actions = await service.take_due(clock["now"])
    await service.execute_actions(actions)
    assert len(test_calls) == 2  # scheduled run suppressed by gate

    manual = await service.run_manual("model_testing")
    assert manual["manual"] is True
    assert len(test_calls) == 4  # owner-initiated run still covers all models
    snapshot = service.snapshot()
    assert snapshot["testing_policy"]["last_automatic_sweep_at"] == gate_at
    assert snapshot["testing_policy"]["last_manual_test_at"] == ISO(clock["now"])


@pytest.mark.asyncio
async def test_newly_added_models_use_bounded_validation_exception(env, monkeypatch):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a", "model-b"]), None),
                ("ok", _models("openrouter", ["model-a", "model-b", "model-c"]), None),
                ("ok", _models("openrouter", ["model-a", "model-b", "model-c", "model-d", "model-e"]), None),
            ],
        },
    )
    _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    test_calls = _install_fake_tester(
        monkeypatch,
        {
            ("openrouter", model): "AVAILABLE"
            for model in ("model-a", "model-b", "model-c", "model-d", "model-e")
        },
    )
    service = mm.get_service()
    await service.run_manual("model_refresh")
    await _due_testing(service, clock)
    actions = await service.take_due(clock["now"])
    await service.execute_actions(actions)
    assert test_calls == [("openrouter", "model-a"), ("openrouter", "model-b")]

    # A new model becomes a bounded validation exception even inside the gate.
    clock["now"] += timedelta(minutes=10)
    await service.run_manual("model_refresh")
    async with service._lock:
        service._state["jobs"]["model_testing"]["next_execution_at"] = ISO(
            clock["now"]
        )
    actions = await service.take_due(clock["now"])
    await service.execute_actions(actions)
    assert test_calls[2:] == [("openrouter", "model-c")]
    result = service.snapshot()["jobs"]["model_testing"]["last_result"]
    assert result["passed"] == 1
    assert service.snapshot()["testing_policy"]["last_automatic_sweep_at"] == ISO(
        clock["now"]
    )

    # Two more new models are STILL bounded by the per-provider sweep cap.
    clock["now"] += timedelta(minutes=1)
    await service.run_manual("model_refresh")
    async with service._lock:
        service._state["jobs"]["model_testing"]["next_execution_at"] = ISO(
            clock["now"]
        )
    actions = await service.take_due(clock["now"])
    await service.execute_actions(actions)
    assert test_calls[3:] == [("openrouter", "model-d"), ("openrouter", "model-e")]


@pytest.mark.asyncio
async def test_credential_change_uses_bounded_validation_exception(env, monkeypatch):
    _store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [("ok", _models("openrouter", ["model-a", "model-b"]), None)],
        },
    )
    _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    test_calls = _install_fake_tester(
        monkeypatch,
        {
            ("openrouter", "model-a"): "AVAILABLE",
            ("openrouter", "model-b"): "AVAILABLE",
        },
    )
    service = mm.get_service()
    await service.run_manual("model_refresh")
    await _due_testing(service, clock)
    actions = await service.take_due(clock["now"])
    await service.execute_actions(actions)
    assert len(test_calls) == 2
    gate_at = service.snapshot()["testing_policy"]["last_automatic_sweep_at"]

    async with service._lock:
        service._state["provider_blocks"]["openrouter"] = {
            "kind": "auth",
            "until": None,
            "credential": "old-fingerprint",
            "reason": "auth_failed",
            "recorded_at": ISO(clock["now"] - timedelta(hours=1)),
        }
    clock["now"] += timedelta(minutes=10)
    async with service._lock:
        service._state["jobs"]["model_testing"]["next_execution_at"] = ISO(
            clock["now"]
        )
    actions = await service.take_due(clock["now"])
    await service.execute_actions(actions)
    assert test_calls[2:] == [("openrouter", "model-a"), ("openrouter", "model-b")]
    snapshot = service.snapshot()
    assert "openrouter" not in snapshot["provider_blocks"]
    assert snapshot["testing_policy"]["validation_pending"] == {}
    assert snapshot["testing_policy"]["last_automatic_sweep_at"] != gate_at
    assert snapshot["testing_policy"]["last_automatic_sweep_at"] == ISO(clock["now"])


@pytest.mark.asyncio
async def test_bounded_sweep_merges_candidate_pool_and_keeps_fallback_health(
    env, monkeypatch
):
    store, clock = env
    statuses = [_status("openrouter")]
    _setup_discovery(
        monkeypatch,
        statuses,
        fetch_plans={
            "openrouter": [
                ("ok", _models("openrouter", ["model-a", "model-b", "model-c"]), None),
            ],
        },
    )
    pm = _manager(monkeypatch, ("openrouter", {"default_model": "primary"}))
    plan: dict[tuple[str, str], Any] = {
        ("openrouter", "model-a"): "AVAILABLE",
        ("openrouter", "model-b"): "AVAILABLE",
        ("openrouter", "model-c"): "AVAILABLE",
    }
    _install_fake_tester(monkeypatch, plan)
    service = mm.get_service()
    await service.run_manual("model_refresh")
    await _due_testing(service, clock)
    actions = await service.take_due(clock["now"])
    await service.execute_actions(actions)
    assert pm.get_model_candidates("openrouter") == ["model-a", "model-b"]
    from backend.ai import candidate_pool

    doc = json.loads(store.documents[candidate_pool.POOL_KEY])
    assert doc["providers"]["openrouter"] == ["model-a", "model-b"]

    clock["now"] += timedelta(hours=1)
    async with service._lock:
        service._state["jobs"]["model_testing"]["next_execution_at"] = ISO(
            clock["now"]
        )
    actions = await service.take_due(clock["now"])
    await service.execute_actions(actions)
    assert pm.get_model_candidates("openrouter") == ["model-a", "model-b", "model-c"]

    # One 24h TTL later, model-a fails model-specifically; fresh sibling c is
    # preserved and b's new success is merged, so fallback stays available.
    plan[("openrouter", "model-a")] = {
        "status": "RATE_LIMITED",
        "retry_after": 10,
        "rate_limit_scope": "model",
    }
    # Move to the 24h boundary of the first sweep: a/b expired, c is fresh.
    clock["now"] += timedelta(seconds=mm.MODEL_SUCCESS_TTL_SECONDS - 3600)
    async with service._lock:
        service._state["jobs"]["model_testing"]["next_execution_at"] = ISO(
            clock["now"]
        )
    actions = await service.take_due(clock["now"])
    await service.execute_actions(actions)
    assert pm.get_model_candidates("openrouter") == ["model-b", "model-c"]
    doc = json.loads(store.documents[candidate_pool.POOL_KEY])
    assert doc["providers"]["openrouter"] == ["model-b", "model-c"]
    health = service.snapshot()["testing_policy"]["models"]["openrouter"]
    assert health["model-a"]["status"] == "RATE_LIMITED"
    assert health["model-b"]["status"] == "AVAILABLE"
    assert health["model-c"]["status"] == "AVAILABLE"


@pytest.mark.asyncio
async def test_unchanged_policy_state_does_not_write_bot_settings(env):
    store, _clock = env
    service = mm.get_service()
    await service.ensure_loaded()
    assert await service._persist_locked() is True
    store.writes.clear()
    assert await service._persist_locked() is True
    assert store.writes == []
    ok, _ = await service.update_job("model_refresh", enabled=False)
    assert ok is True
    assert store.writes == []
