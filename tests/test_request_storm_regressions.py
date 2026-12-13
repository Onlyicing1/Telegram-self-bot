"""Regressions for the 2026-12-09 runtime request storm.

Two independent defects are pinned here:

* a long-overdue interval task used to fail ``advance_interval`` after 1000
  steps, stay due, and make the scheduler poll every second;
* the model tester used to create one task per catalog model and kept
  contacting a provider after its first authentication failure.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from backend.ai import model_tester
from backend.ai.database.task_repository import InMemoryTaskRepository
from backend.ai.discovery import ProviderStatus
from backend.ai.model_discovery import ModelInfo
from backend.ai.providers.base.contract import ProviderResponse
from backend.ai.scheduling import IntervalSchedule, advance_interval, next_occurrence
from backend.ai.task_scheduler import WAKE_INTERVAL_SECONDS, TaskScheduler

OWNER = 77
BASE = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)


def _task_data(**overrides):
    value = {
        "label": "Update Bio",
        "schedule_type": "interval",
        "schedule": {"seconds": 900},
        "timezone": "UTC",
        "next_run_at": BASE - timedelta(days=30),
        "actions": [{"name": "bio_set_text", "arguments": {"text": ""}}],
        "notification_destination": {"chat_id": 1},
    }
    value.update(overrides)
    return value


def _provider(name: str, default_model: str) -> ProviderStatus:
    return ProviderStatus(
        name=name,
        display_name=name.title(),
        env_var=f"AI_{name.upper()}_API_KEY",
        status="available",
        has_key=True,
        validated=True,
        default_model=default_model,
        base_url=f"https://{name}.example/v1",
        icon="◇",
    )


def _catalog(provider: str, count: int) -> list[ModelInfo]:
    return [
        ModelInfo(id=f"{provider}-m{index:02d}", name=f"m{index:02d}", provider=provider)
        for index in range(count)
    ]


def _result(provider: str, model: str, status: str) -> dict:
    return {
        "provider": provider,
        "display_name": provider.title(),
        "icon": "◇",
        "model": model,
        "status": status,
        "error": None if status == "AVAILABLE" else "rejected",
        "latency_s": 0.1,
        "http_status": 200 if status == "AVAILABLE" else 401,
        "retry_after": None,
        "error_type": None,
        "provider_code": None,
        "finish_reason": None,
        "capabilities": [],
    }


def test_interval_advance_is_constant_time_for_a_long_overdue_task():
    previous = datetime(2026, 1, 1, tzinfo=timezone.utc)
    interval = timedelta(seconds=900)
    reference = previous + timedelta(days=30)
    expected = previous + interval * (((reference - previous) // interval) + 1)

    assert advance_interval(previous, interval, reference) == expected
    assert next_occurrence(IntervalSchedule(interval), reference, previous) == expected

    # A tiny interval must not walk the event loop either.
    tiny = timedelta(microseconds=1)
    assert advance_interval(previous, tiny, reference) > reference
    assert next_occurrence(IntervalSchedule(tiny), reference, previous) > reference


@pytest.mark.asyncio
async def test_long_overdue_interval_task_advances_once_without_spinning():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _task_data())

    class Coordinator:
        async def execute(self, occurrence, *, now=None):
            await repo.transition_occurrence(
                OWNER, occurrence.task_id, occurrence.occurrence_key, "succeeded"
            )
            return SimpleNamespace(status="succeeded")

    scheduler = TaskScheduler(repo, OWNER, execution_coordinator=Coordinator())

    assert await scheduler.run_once(BASE) == 1
    updated = await repo.get_task(OWNER, task.id)
    assert updated.next_run_at > BASE
    assert await scheduler.run_once(BASE) == 0


@pytest.mark.asyncio
async def test_past_boundary_hint_uses_the_poll_ceiling_not_one_second():
    repo = InMemoryTaskRepository()
    await repo.create_task(
        OWNER, _task_data(next_run_at=datetime.now(timezone.utc) - timedelta(hours=1))
    )
    scheduler = TaskScheduler(repo, OWNER)

    assert await scheduler._sleep_seconds() == WAKE_INTERVAL_SECONDS


@pytest.mark.asyncio
async def test_invalid_interval_does_not_create_a_one_second_poll():
    repo = InMemoryTaskRepository()
    await repo.create_task(OWNER, _task_data(schedule={"seconds": 0}))
    scheduler = TaskScheduler(repo, OWNER)

    assert await scheduler.run_once(BASE) == 0
    assert await scheduler._sleep_seconds() == WAKE_INTERVAL_SECONDS


@pytest.mark.asyncio
async def test_auth_failure_short_circuits_remaining_models(monkeypatch):
    monkeypatch.setattr(model_tester, "_TEST_CONCURRENCY", 1)
    providers = [_provider("openai", "gpt-4o"), _provider("groq", "llama")]
    catalogs = {"openai": _catalog("openai", 5), "groq": _catalog("groq", 3)}
    calls: list[tuple[str, str]] = []

    async def fake_fetch(provider_name, api_key, base_url, force_refresh=False):
        return catalogs[provider_name]

    async def fake_test(provider, display, icon, model, timeout=8.0):
        calls.append((provider, model))
        status = "AUTH_ERROR" if provider == "openai" else "AVAILABLE"
        return _result(provider, model, status)

    with patch(
        "backend.ai.model_tester.discover_providers", new_callable=AsyncMock
    ) as discover, patch(
        "backend.ai.model_tester._get_env", return_value="fake_key"
    ), patch(
        "backend.ai.model_tester.fetch_models", side_effect=fake_fetch
    ), patch(
        "backend.ai.model_tester.test_single_model", side_effect=fake_test
    ), patch(
        "backend.ai.model_tester._feed_production_candidates", return_value=None
    ):
        discover.return_value = providers
        data = await model_tester.test_all_models(owner_id=0)

    openai_calls = [call for call in calls if call[0] == "openai"]
    assert len(openai_calls) == 1
    openai_results = [item for item in data["results"] if item["provider"] == "openai"]
    assert sum(item["status"] == "AUTH_ERROR" for item in openai_results) == 1
    assert sum(
        item["status"] == "NOT_ATTEMPTED"
        and item["error_type"] == "auth_short_circuit"
        for item in openai_results
    ) == 4
    assert all(
        item["status"] == "AVAILABLE"
        for item in data["results"]
        if item["provider"] == "groq"
    )
    assert data["summary"]["auth_error"] == 1
    assert data["summary"]["not_attempted"] == 4


@pytest.mark.asyncio
async def test_auth_failure_bounds_in_flight_provider_creation(monkeypatch):
    """Only the already-started workers may reach the rejected provider.

    Three workers start three bad models. The first failure blocks the
    provider; the other two are already in flight. The two remaining bad
    models must be skipped WITHOUT creating a provider, while the good
    provider is still tested.
    """
    monkeypatch.setattr(model_tester, "_TEST_CONCURRENCY", 3)
    providers = [_provider("openai", "gpt-4o"), _provider("groq", "llama")]
    catalogs = {"openai": _catalog("openai", 5), "groq": _catalog("groq", 2)}
    created: list[str] = []
    bad_started: list[str] = []
    all_bad_started = asyncio.Event()

    class FakeProvider:
        def __init__(self, name: str) -> None:
            self.name = name

        async def chat(self, messages, **kwargs):
            if self.name == "openai":
                bad_started.append(kwargs.get("model", ""))
                if len(bad_started) >= 3:
                    all_bad_started.set()
                await all_bad_started.wait()
                return ProviderResponse(
                    text="Missing Authentication header",
                    provider_name="openai",
                    success=False,
                    metadata={"http_status": 401},
                )
            return ProviderResponse(
                text="ok", provider_name="groq", success=True,
                metadata={"http_status": 200},
            )

        def shutdown(self) -> None:
            return None

    def fake_create(name, config=None):
        created.append(name)
        return FakeProvider(name)

    async def fake_fetch(provider_name, api_key, base_url, force_refresh=False):
        return catalogs[provider_name]

    with patch(
        "backend.ai.model_tester.discover_providers", new_callable=AsyncMock
    ) as discover, patch(
        "backend.ai.model_tester._get_env", return_value="fake_key"
    ), patch(
        "backend.ai.model_tester.fetch_models", side_effect=fake_fetch
    ), patch.object(
        model_tester.ProviderFactory, "create_provider", side_effect=fake_create
    ), patch(
        "backend.ai.model_tester._feed_production_candidates", return_value=None
    ):
        discover.return_value = providers
        data = await model_tester.test_all_models(owner_id=0)

    assert created.count("openai") == 3
    assert created.count("groq") == 2
    bad_results = [item for item in data["results"] if item["provider"] == "openai"]
    assert sum(item["status"] == "AUTH_ERROR" for item in bad_results) == 3
    skipped = [item for item in bad_results if item["status"] == "NOT_ATTEMPTED"]
    assert len(skipped) == 2
    assert all(item["error_type"] == "auth_short_circuit" for item in skipped)
    assert all(
        item["status"] == "AVAILABLE"
        for item in data["results"]
        if item["provider"] == "groq"
    )
    assert data["summary"]["auth_error"] == 3
    assert data["summary"]["not_attempted"] == 2


@pytest.mark.asyncio
async def test_model_tester_uses_a_fixed_number_of_worker_tasks(monkeypatch):
    monkeypatch.setattr(model_tester, "_TEST_CONCURRENCY", 3)
    targets = [
        {"provider": "openai", "display_name": "OpenAI", "icon": "◇", "model": f"m{i}"}
        for i in range(30)
    ]
    started = asyncio.Event()
    release = asyncio.Event()
    active = 0
    peak = 0

    async def fake_test(provider, display, icon, model, timeout=8.0):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        started.set()
        await release.wait()
        active -= 1
        return _result(provider, model, "AVAILABLE")

    with patch("backend.ai.model_tester.test_single_model", side_effect=fake_test):
        run = asyncio.create_task(
            model_tester._run_targets_bounded(targets, 1.0, None, set())
        )
        await started.wait()
        for _ in range(20):
            if active >= 3:
                break
            await asyncio.sleep(0)
        assert peak == 3
        release.set()
        results, partial = await run

    assert partial is False
    assert len(results) == 30
    assert all(item is not None and item["status"] == "AVAILABLE" for item in results)


@pytest.mark.asyncio
async def test_launch_instrumentation_records_run_id_and_source(monkeypatch, caplog):
    """Each run writes one bounded start and one bounded completion record.

    The record identifies WHICH entry point launched the run (panel or http)
    without carrying a key, a URL, a header or any message content.
    """
    monkeypatch.setattr(model_tester, "_TEST_CONCURRENCY", 1)
    providers = [_provider("openai", "gpt-4o")]
    catalogs = {"openai": _catalog("openai", 2)}

    async def fake_fetch(provider_name, api_key, base_url, force_refresh=False):
        return catalogs[provider_name]

    async def fake_test(provider, display, icon, model, timeout=8.0):
        return _result(provider, model, "AVAILABLE")

    with caplog.at_level("INFO", logger="backend.ai.model_tester"), patch(
        "backend.ai.model_tester.discover_providers", new_callable=AsyncMock
    ) as discover, patch(
        "backend.ai.model_tester._get_env", return_value="fake_key"
    ), patch(
        "backend.ai.model_tester.fetch_models", side_effect=fake_fetch
    ), patch(
        "backend.ai.model_tester.test_single_model", side_effect=fake_test
    ), patch(
        "backend.ai.model_tester._feed_production_candidates", return_value=None
    ):
        discover.return_value = providers
        await model_tester.test_all_models(owner_id=0, source="http")

    started = [r for r in caplog.records if "MODEL_TEST_RUN_START" in r.getMessage()]
    finished = [r for r in caplog.records if "MODEL_TEST_COMPLETE" in r.getMessage()]
    assert len(started) == 1 and len(finished) == 1
    assert "source=http" in started[0].getMessage()
    start_id = started[0].getMessage().split("run_id=")[1].split()[0]
    assert f"run_id={start_id}" in finished[0].getMessage()
    assert "auth_skipped=0" in finished[0].getMessage()

    # An unknown or caller-supplied value is normalised, never echoed.
    assert model_tester._run_source("dashboard?key=secret") == "unknown"
    assert model_tester._run_source("panel") == "panel"


@pytest.mark.asyncio
async def test_summary_separates_auth_skips_from_deadline_skips(monkeypatch):
    monkeypatch.setattr(model_tester, "_TEST_CONCURRENCY", 1)
    providers = [_provider("openai", "gpt-4o")]
    catalogs = {"openai": _catalog("openai", 3)}

    async def fake_fetch(provider_name, api_key, base_url, force_refresh=False):
        return catalogs[provider_name]

    async def fake_test(provider, display, icon, model, timeout=8.0):
        return _result(provider, model, "AUTH_ERROR")

    with patch(
        "backend.ai.model_tester.discover_providers", new_callable=AsyncMock
    ) as discover, patch(
        "backend.ai.model_tester._get_env", return_value="fake_key"
    ), patch(
        "backend.ai.model_tester.fetch_models", side_effect=fake_fetch
    ), patch(
        "backend.ai.model_tester.test_single_model", side_effect=fake_test
    ), patch(
        "backend.ai.model_tester._feed_production_candidates", return_value=None
    ):
        discover.return_value = providers
        data = await model_tester.test_all_models(owner_id=0)

    summary = data["summary"]
    assert summary["auth_error"] == 1
    assert summary["not_attempted"] == 2
    assert summary["auth_short_circuit"] == 2
    assert summary["deadline_not_attempted"] == 0
    assert summary["tested"] == 1
