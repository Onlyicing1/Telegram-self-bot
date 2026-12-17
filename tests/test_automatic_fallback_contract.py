"""Final Automatic Fallback UX and runtime contract regressions.

Covers Task creation, Task editing and Update Bio:

* users can only enable/disable Automatic Fallback; no fallback-model lists,
  selectors, scopes, order controls or extra fallback questions exist;
* legacy fallback list callbacks are refused and legacy stored lists are
  ignored/stripped without a migration;
* enabled fallback dynamically uses the eligible shared Model Testing pool
  (newly eligible models work without editing the Task);
* primary, duplicate, failed/unavailable, quarantined and incompatible models
  are excluded;
* disabled fallback (task toggle OR global switch) never switches models.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from backend.ai import fallback_settings, model_tester
from backend.ai import task_model_routing as routing
from backend.ai.database.task_repository import InMemoryTaskRepository
from backend.ai.providers.base.capabilities import ProviderCapabilities
from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.base.contract import BaseProvider, ProviderResponse
from backend.ai.providers.manager import manager as manager_module
from backend.ai.providers.manager.manager import ProviderManager
from backend.ai.task_candidate import TaskCandidate
from backend.ai.task_creation import TaskCreationService
from backend.ai.task_execution import TaskExecutionCoordinator
from backend.ai.task_management import TaskManagementService
from backend.ai.task_wizard import (
    STEP_MODEL,
    STEP_REVIEW,
    build_candidate,
    draft_from_task,
    routing_label,
)

OWNER = 9410
CHAT = -1041
OPENAI = "openai"
GEMINI = "gemini"
PRIMARY = "gpt-4o-mini"
MESSAGES = [{"role": "user", "content": "hi"}]


@pytest.fixture(autouse=True)
def _clean_runtime(monkeypatch):
    fallback_settings.reset_for_tests()
    monkeypatch.setattr(manager_module, "_RETRY_BACKOFF_SECONDS", 0.0)
    from backend.bot.handlers import taskloom as handler

    handler._drafts.clear()
    handler.reset_model_catalog_cache()
    yield
    fallback_settings.reset_for_tests()
    handler._drafts.clear()
    handler.reset_model_catalog_cache()


@pytest.fixture()
def wizard_env(monkeypatch):
    import backend.ai.database.manager as db_manager
    import backend.bot.handlers.taskloom as handler
    from backend.helper import inline_engine

    repo = InMemoryTaskRepository()

    class _Manager:
        task = repo

    monkeypatch.setattr(db_manager, "get_repository_manager", lambda: _Manager())
    inline_engine.set_owner_id(OWNER)
    handler._drafts.clear()
    handler.register(client=None, owner_id=OWNER, tz_str="UTC")
    yield handler, repo
    handler._drafts.clear()


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _button_rows(buttons) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for row in buttons:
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


def _assert_no_fallback_management(body: str, buttons) -> None:
    lowered = body.lower()
    for forbidden in (
        "add fallback",
        "fallback provider",
        "fallback model",
        "fallback list",
        "**scope:**",
        "**order:**",
    ):
        assert forbidden not in lowered
    for label, data in _button_rows(buttons):
        assert not any(
            token in data
            for token in ("fb_", "model_scope", "model_fb_")
        ), f"fallback-management callback leaked: {data}"
        assert not any(
            token in label.lower()
            for token in ("add fallback", "fallback provider", "fallback model", "scope:", "order:")
        ), f"fallback-management button leaked: {label}"


def _begin_ai(handler, action: str) -> None:
    handler.reset_wizard_draft(OWNER)
    _run(handler._wizard_action(None, f"set:action:{action}", CHAT))
    _run(handler._wizard_action(None, "set:mode:ai", CHAT))


def _provider_index(provider: str) -> int:
    return next(
        index
        for index, item in enumerate(routing.chat_provider_choices())
        if item["name"] == provider
    )


def _select_manual_primary(handler, provider: str, model: str, *, toggle: bool) -> str:
    _run(handler._wizard_action(None, "step:model", CHAT))
    _run(handler._wizard_action(None, "set:model_mode:manual", CHAT))
    _run(handler._wizard_action(None, f"set:model_provider:{_provider_index(provider)}", CHAT))
    models = handler._model_choices(provider)
    assert models, "the provider catalog must be available"
    selected = model if model in models else models[0]
    _run(handler._wizard_action(None, f"set:model_name:{models.index(selected)}", CHAT))
    _run(handler._wizard_action(None, f"set:model_fallback:{1 if toggle else 0}", CHAT))
    return selected


def _create_ai_task(handler, repo, action: str, *, toggle: bool) -> tuple[Any, str]:
    _begin_ai(handler, action)
    selected = _select_manual_primary(handler, OPENAI, PRIMARY, toggle=toggle)
    _run(handler._wizard_input_handler("interval")("10", CHAT, 1, 0, 0))
    _run(handler._wizard_action(None, "step:review", CHAT))
    _run(handler._wizard_action(None, "create", CHAT))
    tasks = _run(repo.list_tasks(OWNER))
    assert len(tasks) == 1
    return tasks[0], selected


# ── UX: creation, editing and Update Bio offer only the toggle ──────────────


def test_task_creation_flow_exposes_only_primary_and_fallback_toggle(wizard_env):
    handler, repo = wizard_env
    handler.reset_wizard_draft(OWNER)
    _run(handler._wizard_action(None, "set:action:username", CHAT))
    _run(handler._wizard_action(None, "set:mode:ai", CHAT))
    _run(handler._wizard_action(None, "step:model", CHAT))

    title, body, buttons = handler._wizard_render(handler._draft(OWNER))
    assert title == "＋ New task"
    data = [value for _label, value in _button_rows(buttons)]
    assert "action:taskloom_wizard:set:model_mode:auto" in data
    assert "action:taskloom_wizard:set:model_mode:manual" in data
    _assert_no_fallback_management(body, buttons)

    _run(handler._wizard_action(None, "set:model_mode:manual", CHAT))
    _title, body, buttons = handler._wizard_render(handler._draft(OWNER))
    assert "Choose the primary provider." in body
    data = [value for _label, value in _button_rows(buttons)]
    assert any(value.startswith("action:taskloom_wizard:set:model_provider:") for value in data)
    _assert_no_fallback_management(body, buttons)

    _run(handler._wizard_action(None, f"set:model_provider:{_provider_index(OPENAI)}", CHAT))
    _title, body, buttons = handler._wizard_render(handler._draft(OWNER))
    assert "Choose the exact model from openai." in body
    data = [value for _label, value in _button_rows(buttons)]
    assert any(value.startswith("action:taskloom_wizard:set:model_name:") for value in data)
    _assert_no_fallback_management(body, buttons)

    models = handler._model_choices(OPENAI)
    selected = PRIMARY if PRIMARY in models else models[0]
    _run(handler._wizard_action(None, f"set:model_name:{models.index(selected)}", CHAT))
    _title, body, buttons = handler._wizard_render(handler._draft(OWNER))
    assert "**Automatic Fallback:** Off" in body
    data = [value for _label, value in _button_rows(buttons)]
    assert "action:taskloom_wizard:set:model_fallback:1" in data
    _assert_no_fallback_management(body, buttons)

    # Legacy fallback-selection callbacks cannot mutate the draft.
    for action in (
        "set:model_scope:cross",
        "set:fb_provider:0",
        "set:fb_model:0",
        "set:fb_up:0",
        "set:fb_down:0",
        "set:fb_del:0",
    ):
        _run(handler._wizard_action(None, action, CHAT))
        draft = handler._draft(OWNER)
        assert draft.model_provider == OPENAI
        assert draft.model_name == selected
        assert draft.fallback_enabled is False
        assert "cannot be selected" in draft.notice
        assert not hasattr(draft, "fallback_entries")
        assert not hasattr(draft, "fallback_scope")

    _run(handler._wizard_action(None, "step:model", CHAT))
    _run(handler._wizard_action(None, "set:model_fallback:1", CHAT))
    _title, body, buttons = handler._wizard_render(handler._draft(OWNER))
    assert "**Automatic Fallback:** On" in body
    data = [value for _label, value in _button_rows(buttons)]
    assert "action:taskloom_wizard:set:model_fallback:0" in data
    _assert_no_fallback_management(body, buttons)

    _run(handler._wizard_input_handler("interval")("10", CHAT, 1, 0, 0))
    _run(handler._wizard_action(None, "step:review", CHAT))
    _title, body, buttons = handler._wizard_render(handler._draft(OWNER))
    assert f"{OPENAI}/{selected}" in body
    assert "**Automatic Fallback:** On" in body
    assert "fallbacks" not in body
    _assert_no_fallback_management(body, buttons)

    _run(handler._wizard_action(None, "create", CHAT))
    task = _run(repo.list_tasks(OWNER))[0]
    assert task.model_routing == {
        "mode": "manual",
        "provider": OPENAI,
        "model": selected,
        "fallback": True,
    }
    assert "fallbacks" not in task.model_routing
    assert "fallback_scope" not in task.model_routing


def test_update_bio_creation_and_edit_follow_exactly_the_same_contract(wizard_env):
    handler, repo = wizard_env
    _begin_ai(handler, "bio")
    selected = _select_manual_primary(handler, OPENAI, PRIMARY, toggle=True)
    _title, model_body, model_buttons = handler._wizard_render(handler._draft(OWNER))
    assert "**Automatic Fallback:** On" in model_body
    _assert_no_fallback_management(model_body, model_buttons)

    _run(handler._wizard_input_handler("interval")("10", CHAT, 1, 0, 0))
    _run(handler._wizard_action(None, "step:review", CHAT))
    _title, review_body, review_buttons = handler._wizard_render(handler._draft(OWNER))
    assert "**Action:** Update Bio" in review_body
    assert f"{OPENAI}/{selected}" in review_body
    assert "**Automatic Fallback:** On" in review_body
    _assert_no_fallback_management(review_body, review_buttons)
    _run(handler._wizard_action(None, "create", CHAT))

    task = _run(repo.list_tasks(OWNER))[0]
    assert task.label == "Update Bio"
    canonical = {
        "mode": "manual",
        "provider": OPENAI,
        "model": selected,
        "fallback": True,
    }
    assert task.model_routing == canonical

    # Reopen the Update Bio task in the editor: the model page still offers
    # only the primary and the Automatic Fallback toggle.
    _run(handler._wizard_panel(None, f"edit:{task.id}"))
    reopened = handler._draft(OWNER)
    assert reopened.fallback_enabled is True
    assert not hasattr(reopened, "fallback_entries")
    _run(handler._wizard_action(None, f"step:{STEP_MODEL}", CHAT))
    _title, body, buttons = handler._wizard_render(handler._draft(OWNER))
    assert "**Automatic Fallback:** On" in body
    _assert_no_fallback_management(body, buttons)

    _run(handler._wizard_action(None, "set:model_fallback:0", CHAT))
    _title, body, buttons = handler._wizard_render(handler._draft(OWNER))
    assert "**Automatic Fallback:** Off" in body
    _assert_no_fallback_management(body, buttons)
    _run(handler._wizard_action(None, f"step:{STEP_REVIEW}", CHAT))
    _title, review_body, _buttons = handler._wizard_render(handler._draft(OWNER))
    assert "**Automatic Fallback:** Off" in review_body
    _run(handler._wizard_action(None, "create", CHAT))

    updated = _run(repo.get_task(OWNER, task.id))
    assert updated.model_routing == {**canonical, "fallback": False}
    assert updated.model_routing["model"] == selected
    assert "fallbacks" not in updated.model_routing
    assert "fallback_scope" not in updated.model_routing


# ── Legacy stored fallback lists stay safe everywhere ───────────────────────


def test_legacy_fallback_lists_are_stripped_on_create_edit_and_unchanged_update():
    repo = InMemoryTaskRepository()
    legacy_route = {
        "mode": "manual",
        "provider": OPENAI,
        "model": PRIMARY,
        "fallback": True,
        "fallback_scope": "cross_provider",
        "fallbacks": [
            {"provider": OPENAI, "model": "gpt-3.5-turbo"},
            {"provider": GEMINI, "model": "gemini-2.5-flash"},
        ],
    }
    canonical = {
        "mode": "manual",
        "provider": OPENAI,
        "model": PRIMARY,
        "fallback": True,
    }
    candidate_payload = {
        "label": "bio",
        "schedule_type": "interval",
        "schedule": {"seconds": 600},
        "timezone": "UTC",
        "actions": [{"name": "bio_set_text", "arguments": {"text": ""}}],
        "notification_destination": {"chat_id": CHAT},
        "ai_instruction": "update my bio, with a randomly generated dialogue",
        "model_routing": legacy_route,
    }
    candidate = TaskCandidate.from_untrusted(candidate_payload)
    assert candidate.model_routing == canonical

    now = datetime.now(timezone.utc)
    created = _run(TaskCreationService(repo, OWNER).create(
        candidate.as_creation_candidate(), now,
    ))
    assert created.model_routing == canonical

    # An unchanged-task update that does not speak about routing keeps the
    # canonical stored toggle/primary instead of reintroducing legacy fields.
    unchanged = dict(candidate.as_creation_candidate())
    unchanged.pop("model_routing")
    unchanged["label"] = "renamed"
    kept = _run(TaskManagementService(repo, OWNER).update_definition(
        created.id, created.version, unchanged, now,
    ))
    assert kept.model_routing == canonical

    # An update that still carries a legacy list normalizes it away.
    legacy_update = dict(candidate.as_creation_candidate())
    legacy_update["model_routing"] = legacy_route
    resaved = _run(TaskManagementService(repo, OWNER).update_definition(
        kept.id, kept.version, legacy_update, now,
    ))
    assert resaved.model_routing == canonical

    # Stored execution routing and the editor draft never expose the list.
    resolved = TaskExecutionCoordinator._task_routing(
        SimpleNamespace(model_routing={}),
        SimpleNamespace(model_routing=legacy_route),
    )
    assert resolved == canonical
    legacy_task = SimpleNamespace(
        actions=[{"name": "bio_set_text", "arguments": {"text": ""}}],
        schedule_type="interval",
        schedule={"seconds": 600},
        timezone="UTC",
        label="Update Bio",
        ai_instruction="update my bio, with a randomly generated dialogue",
        model_routing=legacy_route,
        id=created.id,
        version=created.version,
    )
    draft = draft_from_task(legacy_task)
    assert draft.fallback_enabled is True
    assert not hasattr(draft, "fallback_entries")
    assert not hasattr(draft, "fallback_scope")
    label = routing_label(draft)
    assert "Automatic Fallback on" in label
    assert "gpt-3.5-turbo" not in label and "gemini-2.5-flash" not in label
    rebuilt = build_candidate(draft, CHAT, now)
    assert rebuilt["model_routing"] == canonical


# ── Runtime: dynamic shared pool, exclusions, disabled toggle ────────────────


class _Probe:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []


class _Provider(BaseProvider):
    def __init__(
        self,
        name: str,
        model: str = "primary",
        *,
        responses: dict[str, list[ProviderResponse]] | None = None,
        probe: _Probe | None = None,
        supports_tools: bool = True,
        enabled: bool = True,
        health_override: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(
            ProviderConfig(provider_name=name, enabled=enabled, default_model=model)
        )
        self._name = name
        self._responses = {
            key: list(value) for key, value in (responses or {}).items()
        }
        self._probe = probe or _Probe()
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
        self._probe.calls.append((self._name, model))
        queue = self._responses.get(model) or self._responses.get("*")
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


def _ok(text: str = "ok") -> ProviderResponse:
    return ProviderResponse(text=text, provider_name="", success=True)


def _fail(category: str = "model_not_found", **meta: Any) -> ProviderResponse:
    payload: dict[str, Any] = {"failure_type": category, **meta}
    if category == "model_not_found":
        payload.setdefault("http_status", 404)
    return ProviderResponse(text=category, provider_name="", success=False, metadata=payload)


def _manager(*providers: _Provider) -> ProviderManager:
    pm = ProviderManager()
    for provider in providers:
        pm.register_provider(provider)
    if providers:
        pm.switch_provider(providers[0].name)
    pm._fallback_chain = []
    return pm


class _Status:
    def __init__(self, name: str, default_model: str = "") -> None:
        self.name = name
        self.default_model = default_model
        self.capability_kind = "chat"
        self.has_key = True


def _feed(pm: ProviderManager, results: list[dict[str, Any]], statuses: list[_Status]) -> None:
    import backend.ai.engine.engine as engine_module

    with patch.object(
        engine_module, "get_engine",
        lambda: SimpleNamespace(provider_manager=pm),
    ):
        model_tester._feed_production_candidates(results, {}, statuses)


def _available(provider: str, model: str, **extra: Any) -> dict[str, Any]:
    return {"provider": provider, "model": model, "status": "AVAILABLE", **extra}


@pytest.mark.asyncio
async def test_enabled_fallback_uses_model_testing_pool_dynamically_without_task_edit():
    probe = _Probe()
    gemini = _Provider(
        GEMINI,
        "default-gemini",
        responses={"gemini-3.5-flash": [_fail("request"), _fail("request")]},
        probe=probe,
    )
    openai = _Provider(
        OPENAI,
        "default-openai",
        responses={
            "gpt-tested": [_ok("first")],
            "gpt-new": [_ok("second")],
        },
        probe=probe,
    )
    pm = _manager(gemini, openai)
    route = {
        "mode": "manual",
        "provider": GEMINI,
        "model": "gemini-3.5-flash",
        "fallback": True,
        "fallback_scope": "cross_provider",
        "fallbacks": [{"provider": OPENAI, "model": "legacy-listed"}],
    }
    statuses = [_Status(GEMINI, "default-gemini"), _Status(OPENAI, "default-openai")]

    _feed(
        pm,
        [
            _available(OPENAI, "gpt-tested"),
            {"provider": OPENAI, "model": "failed-model", "status": "PROVIDER_ERROR"},
            {"provider": OPENAI, "model": "untested-model", "status": "NOT_TESTED"},
            _available(OPENAI, "cached-model", cached=True),
        ],
        statuses,
    )
    assert pm._model_candidates[OPENAI] == ["gpt-tested"]

    first = await pm.chat(MESSAGES, routing=route)
    assert first.success is True
    assert probe.calls == [
        (GEMINI, "gemini-3.5-flash"),
        (OPENAI, "gpt-tested"),
    ]
    evidence = first.metadata["routing"]
    assert evidence["fallback_occurred"] is True
    assert evidence["fallback_enabled"] is True
    assert "configured_fallbacks" not in evidence
    assert "fallback_scope" not in evidence

    # A newly eligible Model Testing model participates automatically; the
    # stored Task route did not change or need an edit.
    _feed(pm, [_available(OPENAI, "gpt-new")], statuses)
    second = await pm.chat(MESSAGES, routing=route)
    assert second.success is True
    assert probe.calls[-1] == (OPENAI, "gpt-new")
    assert probe.calls == [
        (GEMINI, "gemini-3.5-flash"),
        (OPENAI, "gpt-tested"),
        (GEMINI, "gemini-3.5-flash"),
        (OPENAI, "gpt-new"),
    ]
    assert route == {
        "mode": "manual",
        "provider": GEMINI,
        "model": "gemini-3.5-flash",
        "fallback": True,
        "fallback_scope": "cross_provider",
        "fallbacks": [{"provider": OPENAI, "model": "legacy-listed"}],
    }


@pytest.mark.asyncio
async def test_enabled_fallback_excludes_primary_duplicates_failed_unavailable_quarantined_and_incompatible():
    probe = _Probe()
    primary = _Provider(
        "p", "primary", responses={"primary": [_fail()]}, probe=probe,
    )
    good = _Provider(
        "good", "default", responses={"m-good": [_ok("served")]}, probe=probe,
    )
    disabled = _Provider("disabled", "default", enabled=False, probe=probe)
    noauth = _Provider(
        "noauth", "default",
        health_override={"healthy": False, "reason": "no API key"},
        probe=probe,
    )
    sick = _Provider(
        "sick", "default",
        health_override={"healthy": False, "reason": "upstream down"},
        probe=probe,
    )
    cool = _Provider("cool", "default", probe=probe)
    quar = _Provider("quar", "default", probe=probe)
    notool = _Provider("notool", "default", supports_tools=False, probe=probe)
    providers = (primary, good, disabled, noauth, sick, cool, quar, notool)
    pm = _manager(*providers)
    pm.apply_fallback_settings(
        {"enabled": True, "failure_threshold": 2, "quarantine_seconds": 600}
    )
    pm.set_model_candidates(
        "p",
        ["primary", "primary", "p-cool", "p-quar", "p-dead", "p-toolbad"],
    )
    pm.set_model_candidates("good", ["m-good", "m-good"])
    for provider in (disabled, noauth, sick, cool, quar, notool):
        pm.set_model_candidates(provider.name, [f"m-{provider.name}", f"m-{provider.name}"])

    pm._health.mark_cooling_down("cool", 60)
    pm._health.record_failure("quar", "server", None)
    pm._health.record_failure("quar", "server", None)
    pm._mark_model_cooling("p", "p-cool", 60, "rate_limited")
    pm._health.record_model_failure("p", "p-quar", "timeout")
    pm._health.record_model_failure("p", "p-quar", "timeout")
    pm._mark_model_unavailable("p", "p-dead")
    pm._mark_tool_incompatible("p", "p-toolbad")

    response = await pm.chat(
        MESSAGES,
        tools=[{"name": "x"}],
        routing={
            "mode": "manual",
            "provider": "p",
            "model": "primary",
            "fallback": True,
        },
    )

    assert response.success is True
    assert primary.calls == ["primary"]  # duplicate primary never retried
    assert good.calls == ["m-good"]  # duplicate candidate tried once
    for provider in (disabled, noauth, sick, cool, quar, notool):
        assert provider.calls == []

    skipped = {
        (entry.get("provider"), entry.get("model")): entry.get("reason")
        for entry in response.metadata["provider_matrix"]
        if entry.get("outcome") == "skipped"
    }
    assert skipped[("p", "p-cool")] == "cooling_down"
    assert skipped[("p", "p-quar")] == "quarantined"
    assert skipped[("p", "p-dead")] == "model=p-dead:unavailable"
    assert skipped[("p", "p-toolbad")] == "model=p-toolbad:tool_incompatible"
    assert skipped[("disabled", "m-disabled")] == "disabled"
    assert skipped[("noauth", "m-noauth")] == "credentials_missing"
    assert skipped[("sick", "m-sick")] == "unhealthy"
    assert skipped[("cool", "m-cool")] == "cooling_down"
    assert skipped[("quar", "m-quar")] == "quarantined"
    assert skipped[("notool", "m-notool")] == "capability=no_tool_calls"

    evidence = response.metadata["routing"]
    assert evidence["fallback_occurred"] is True
    assert (evidence["actual_provider"], evidence["actual_model"]) == ("good", "m-good")
    assert "configured_fallbacks" not in evidence
    assert sum(
        1 for item in evidence["attempts"]
        if (item["provider"], item["model"], item["outcome"])
        == ("good", "m-good", "success")
    ) == 1
    assert sum(
        1 for item in evidence["attempts"]
        if (item["provider"], item["model"], item["outcome"])
        == ("p", "primary", "failed")
    ) == 1


@pytest.mark.asyncio
async def test_disabled_fallback_never_switches_model_for_task_or_global_toggle():
    probe = _Probe()
    provider = _Provider(
        "p",
        "primary",
        responses={"primary": [_fail("request"), _fail("request")]},
        probe=probe,
    )
    pm = _manager(provider)
    pm.set_model_candidates("p", ["backup"])
    provider._responses["backup"] = [_ok("should-not-run"), _ok("should-not-run")]

    task_off = await pm.chat(
        MESSAGES,
        routing={"mode": "manual", "provider": "p", "model": "primary", "fallback": False},
    )
    assert task_off.success is False
    assert probe.calls == [("p", "primary")]
    assert task_off.metadata["routing"]["fallback_occurred"] is False
    assert task_off.metadata["routing"]["fallback_enabled"] is False
    assert provider.calls == ["primary"]

    # Global Automatic Fallback OFF: task toggle ON still never switches.
    provider.calls.clear()
    probe.calls.clear()
    pm.apply_fallback_settings(
        {"enabled": False, "failure_threshold": 5, "quarantine_seconds": 600}
    )
    global_off = await pm.chat(
        MESSAGES,
        routing={
            "mode": "manual",
            "provider": "p",
            "model": "primary",
            "fallback": True,
            "fallback_scope": "same_provider",
            "fallbacks": [{"provider": "p", "model": "backup"}],
        },
    )
    assert global_off.success is False
    assert probe.calls == [("p", "primary")]
    assert provider.calls == ["primary"]
    evidence = global_off.metadata["routing"]
    assert evidence["fallback_occurred"] is False
    assert evidence["fallback_enabled"] is True
    assert evidence["automatic_fallback_enabled"] is False


def test_update_bio_runtime_uses_shared_pool_and_honors_toggle_off(wizard_env):
    handler, repo = wizard_env
    task, selected = _create_ai_task(handler, repo, "bio", toggle=True)
    assert task.label == "Update Bio"
    assert task.model_routing["fallback"] is True

    probe = _Probe()
    primary = _Provider(
        OPENAI,
        "default-openai",
        responses={selected: [_fail("request"), _fail("request"), _fail("request")]},
        probe=probe,
    )
    backup = _Provider(
        GEMINI,
        "default-gemini",
        responses={"gpt-tested": [_ok("served")]},
        probe=probe,
    )
    pm = _manager(primary, backup)
    pm.set_model_candidates(GEMINI, ["gpt-tested"])

    resolved = TaskExecutionCoordinator._task_routing(
        SimpleNamespace(model_routing={}), task,
    )
    assert resolved == {
        "mode": "manual",
        "provider": OPENAI,
        "model": selected,
        "fallback": True,
    }
    first = _run(pm.chat(MESSAGES, routing=resolved))
    assert first.success is True
    assert probe.calls == [(OPENAI, selected), (GEMINI, "gpt-tested")]
    assert first.metadata["routing"]["fallback_occurred"] is True

    # Edit the same Update Bio task through the wizard toggle only.
    draft = draft_from_task(task)
    assert draft.fallback_enabled is True
    now = datetime.now(timezone.utc)
    disabled_candidate = build_candidate(
        draft.updated(fallback_enabled=False), CHAT, now,
    )
    updated = _run(TaskManagementService(repo, OWNER).update_definition(
        task.id,
        task.version,
        TaskCandidate.from_untrusted(disabled_candidate).as_creation_candidate(),
        now,
    ))
    assert updated is not None
    assert updated.model_routing == {
        "mode": "manual",
        "provider": OPENAI,
        "model": selected,
        "fallback": False,
    }

    probe.calls.clear()
    primary.calls.clear()
    resolved_off = TaskExecutionCoordinator._task_routing(
        SimpleNamespace(model_routing={}), updated,
    )
    second = _run(pm.chat(MESSAGES, routing=resolved_off))
    assert second.success is False
    assert probe.calls == [(OPENAI, selected)]
    assert primary.calls == [selected]
    assert second.metadata["routing"]["fallback_occurred"] is False
