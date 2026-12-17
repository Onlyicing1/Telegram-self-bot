"""Per-task AI model routing: primary + Automatic Fallback toggle contract.

Covered contract:

- Empty routing means AUTO: the existing owner-wide routing is untouched and
  no routing metadata is produced.
- MANUAL names one exact catalog (provider, model) plus ONE Automatic
  Fallback on/off toggle. Fallback models are never selected, listed, stored
  or managed by the user; legacy stored lists/scopes are ignored and stripped.
- Every primary pair is validated against the EXISTING provider catalog; an
  unknown provider or model is refused, never substituted.
- Fallback OFF tries only the primary and reports failure.
- Fallback ON uses eligible candidates from the dynamic shared Model Testing
  pool automatically (never a user-configured subset).
- Execution metadata records the primary pair, the actual pair, whether a
  fallback happened, why, and the attempt order — never a fallback-model list.
- The wizard stores the toggle on creation AND editing, and reopening the
  editor shows only the primary selection and toggle.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from backend.ai import task_model_routing as routing
from backend.ai.database.task_repository import InMemoryTaskRepository
from backend.ai.providers.base.capabilities import ProviderCapabilities
from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.base.contract import BaseProvider, ProviderResponse
from backend.ai.providers.manager.manager import ProviderManager
from backend.ai.task_candidate import TaskCandidate, TaskCandidateError
from backend.ai.task_creation import TaskCreationService
from backend.ai.task_management import TaskManagementService
from backend.ai.task_wizard import (
    STEP_MODEL,
    STEP_REVIEW,
    TaskDraft,
    TaskWizardError,
    build_candidate,
    draft_from_task,
    review_lines,
)

OWNER = 7300
CHAT = -1003
OPENAI = "openai"
PRIMARY = "gpt-4o-mini"
SECONDARY = "gpt-4o"
GEMINI = "gemini"
GEMINI_MODEL = "gemini-2.5-flash"

# ── contract ───────────────────────────────────────────────────────────────


def test_auto_is_the_default_and_stores_nothing():
    assert routing.normalize_routing(None) == {}
    assert routing.normalize_routing({}) == {}
    assert routing.normalize_routing({"mode": "auto"}) == {}
    assert routing.routing_for_manager({}) is None
    assert routing.describe({}) == "Auto (default routing)"


def test_manual_requires_a_real_catalog_pair():
    assert routing.valid_pair(OPENAI, PRIMARY)
    assert not routing.valid_pair(OPENAI, "not-a-real-model")
    assert not routing.valid_pair("not-a-provider", PRIMARY)
    with pytest.raises(routing.TaskModelRoutingError):
        routing.normalize_routing({"mode": "manual", "provider": OPENAI, "model": "invented"})
    with pytest.raises(routing.TaskModelRoutingError):
        routing.normalize_routing({"mode": "manual", "provider": "nope", "model": PRIMARY})


CANONICAL = {
    "mode": "manual", "provider": OPENAI, "model": PRIMARY, "fallback": True,
}


def test_legacy_fallback_fields_are_ignored_and_never_returned():
    value = routing.normalize_routing({
        "mode": "manual", "provider": OPENAI, "model": PRIMARY,
        "fallback": True, "fallback_scope": "cross_provider",
        "fallbacks": [{"provider": GEMINI, "model": GEMINI_MODEL}],
    })
    assert value == CANONICAL
    assert "fallback_scope" not in value and "fallbacks" not in value
    assert routing.routing_pairs(value) == [(OPENAI, PRIMARY)]


def test_legacy_fallback_fields_are_tolerated_with_fallback_off():
    value = routing.normalize_routing({
        "mode": "manual", "provider": OPENAI, "model": PRIMARY,
        "fallback": False,
        "fallbacks": [{"provider": OPENAI, "model": SECONDARY}],
    })
    assert value == {**CANONICAL, "fallback": False}
    assert routing.routing_pairs(value) == [(OPENAI, PRIMARY)]


def test_fallback_on_without_manual_alternates_is_valid():
    value = routing.normalize_routing(CANONICAL)
    assert value == CANONICAL
    assert routing.routing_pairs(value) == [(OPENAI, PRIMARY)]
    description = routing.describe(value)
    assert "Automatic Fallback on" in description
    assert "shared pool" in description


def test_an_already_stored_legacy_route_stays_readable_without_its_list():
    from types import SimpleNamespace

    stored = {
        "mode": "manual", "provider": OPENAI, "model": PRIMARY,
        "fallback": True, "fallback_scope": "same_provider",
        "fallbacks": [{"provider": OPENAI, "model": SECONDARY}],
    }
    normalized = routing.normalize_routing(stored, require_catalog=False)
    assert normalized == CANONICAL
    assert routing.routing_from_task(SimpleNamespace(model_routing=stored)) == CANONICAL
    assert routing.routing_for_manager(stored) == CANONICAL
    assert routing.routing_pairs(stored) == [(OPENAI, PRIMARY)]


def test_arbitrarily_long_or_invalid_legacy_list_is_stripped_not_validated():
    legacy = [{"provider": "not-a-provider", "model": f"invented-{i}"} for i in range(10)]
    value = routing.normalize_routing({
        "mode": "manual", "provider": OPENAI, "model": PRIMARY,
        "fallback": True, "fallbacks": legacy,
    })
    assert value == CANONICAL


def test_the_wizard_accepts_fallback_on_with_no_manual_entries():
    draft = _bio_draft(
        model_mode="manual", model_provider=OPENAI, model_name=PRIMARY,
        fallback_enabled=True,
    )
    candidate = build_candidate(draft)
    assert candidate["model_routing"] == CANONICAL
    from backend.ai.task_wizard import routing_problem
    assert routing_problem(draft) is None
    lines = dict(review_lines(draft))
    assert lines["Automatic Fallback"] == "On"
    assert "shared pool" in lines["Model"]


def test_task_with_legacy_fallback_list_is_created_with_canonical_route():
    from datetime import datetime, timezone

    repo = InMemoryTaskRepository()
    candidate = _bio_candidate(_manual(
        fallback=True, scope="cross_provider",
        fallbacks=[{"provider": GEMINI, "model": GEMINI_MODEL}],
    ))
    reference = datetime.now(timezone.utc)
    created = _run(TaskCreationService(repo, OWNER).create(candidate, reference))
    assert created.model_routing == CANONICAL

    updated = _run(TaskManagementService(repo, OWNER).update_definition(
        created.id, created.version, candidate, reference,
    ))
    assert updated is not None
    assert updated.model_routing == CANONICAL
    reloaded = _run(repo.get_task(OWNER, created.id))
    assert reloaded.model_routing == CANONICAL


def test_wizard_draft_from_legacy_task_hides_and_strips_fallback_list():
    from types import SimpleNamespace
    from backend.ai.task_wizard import routing_label

    stored = _manual(
        fallback=True, scope="cross_provider",
        fallbacks=[{"provider": GEMINI, "model": GEMINI_MODEL}],
    )
    legacy_task = SimpleNamespace(
        actions=[{"name": "bio_set_text", "arguments": {"text": ""}}],
        schedule_type="interval",
        schedule={"seconds": 600},
        timezone="UTC",
        label="Update Bio",
        ai_instruction="update my bio, with a randomly generated dialogue",
        model_routing=stored,
        id=1,
        version=1,
    )
    draft = draft_from_task(legacy_task)
    assert draft.fallback_enabled is True
    assert (draft.model_provider, draft.model_name) == (OPENAI, PRIMARY)
    assert not hasattr(draft, "fallback_entries")
    assert not hasattr(draft, "fallback_scope")
    assert not hasattr(draft, "fallback_pick_provider")
    assert "Automatic Fallback on" in routing_label(draft)
    assert GEMINI_MODEL not in routing_label(draft)
    rebuilt = build_candidate(draft)
    assert rebuilt["model_routing"] == CANONICAL


def test_legacy_fallback_list_cannot_add_or_reorder_candidates():
    value = routing.normalize_routing({
        "mode": "manual", "provider": OPENAI, "model": PRIMARY,
        "fallback": True, "fallback_scope": "cross_provider",
        "fallbacks": [
            {"provider": GEMINI, "model": GEMINI_MODEL},
            {"provider": OPENAI, "model": SECONDARY},
            {"provider": OPENAI, "model": PRIMARY},
        ],
    })
    assert value == CANONICAL
    assert routing.routing_pairs(value) == [(OPENAI, PRIMARY)]


# ── wizard candidate and prefill ───────────────────────────────────────────


def _bio_draft(**overrides) -> TaskDraft:
    value = dict(
        action="bio",
        content_mode="ai",
        schedule_type="interval",
        interval_minutes=10,
        timezone="UTC",
        step=STEP_REVIEW,
    )
    value.update(overrides)
    return TaskDraft(**value)


def test_build_candidate_embeds_only_primary_and_fallback_toggle():
    draft = _bio_draft(
        model_mode="manual",
        model_provider=OPENAI,
        model_name=PRIMARY,
        fallback_enabled=True,
    )
    candidate = build_candidate(draft)
    assert candidate["model_routing"] == CANONICAL
    assert "fallbacks" not in candidate["model_routing"]
    assert "fallback_scope" not in candidate["model_routing"]
    rows = dict(review_lines(draft))
    assert rows["Model"].startswith(f"{OPENAI}/{PRIMARY}")
    assert rows["Automatic Fallback"] == "On"


def test_static_tasks_carry_no_routing():
    draft = TaskDraft(
        action="message", content_mode="static", text="hello",
        schedule_type="interval", interval_minutes=5, timezone="UTC",
    )
    assert build_candidate(draft)["model_routing"] == {}


def test_an_invalid_selection_fails_at_candidate_build():
    draft = _bio_draft(model_mode="manual", model_provider=OPENAI, model_name="made-up")
    with pytest.raises(TaskWizardError):
        build_candidate(draft)


def test_draft_from_task_prefills_every_setting():
    task = type("Task", (), {
        "actions": [{"name": "bio_set_text", "arguments": {"text": ""}}],
        "schedule_type": "interval",
        "schedule": {"seconds": 600},
        "timezone": "UTC",
        "label": "bio",
        "ai_instruction": "update my bio, with a randomly generated dialogue",
        "model_routing": {
            "mode": "manual", "provider": OPENAI, "model": PRIMARY,
            "fallback": True, "fallback_scope": "cross_provider",
            "fallbacks": [{"provider": GEMINI, "model": GEMINI_MODEL}],
        },
    })()
    draft = draft_from_task(task)
    assert draft.model_mode == "manual"
    assert (draft.model_provider, draft.model_name) == (OPENAI, PRIMARY)
    assert draft.fallback_enabled is True
    assert not hasattr(draft, "fallback_scope")
    assert not hasattr(draft, "fallback_entries")


def test_task_candidate_keeps_an_absent_routing_absent():
    candidate = TaskCandidate.from_untrusted({
        "label": "bio",
        "schedule_type": "interval",
        "schedule": {"seconds": 600},
        "timezone": "UTC",
        "actions": [{"name": "bio_set_text", "arguments": {"text": ""}}],
        "notification_destination": {},
        "ai_instruction": "update my bio, with a randomly generated dialogue",
    })
    assert candidate.model_routing is None
    assert "model_routing" not in candidate.as_creation_candidate()


# ── ProviderManager routing path ───────────────────────────────────────────


class _Probe:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []


class _ModelProvider(BaseProvider):
    """Scripted provider that records the model each request actually asked."""

    def __init__(self, name: str, model: str, probe: _Probe, *, ok_models: set[str]) -> None:
        super().__init__(ProviderConfig(provider_name=name, enabled=True, default_model=model))
        self._name = name
        self._probe = probe
        self._ok_models = set(ok_models)

    @property
    def name(self) -> str:
        return self._name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(supports_tools=True, supports_function_call=True, supports_json=True)

    async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> ProviderResponse:
        model = str(kwargs.get("model") or self._config.default_model or "")
        self._probe.calls.append((self._name, model))
        await asyncio.sleep(0)
        if model in self._ok_models:
            return ProviderResponse(text="ok", provider_name=self._name, success=True)
        return ProviderResponse(
            text="bad request",
            provider_name=self._name,
            success=False,
            metadata={"failure_type": "request"},
        )

    def initialize(self) -> None:
        return None

    def shutdown(self) -> None:
        return None

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    def health(self) -> dict[str, Any]:
        return {"healthy": True}


def _manager(probe: _Probe, *, ok_openai: set[str] = frozenset(), ok_gemini: set[str] = frozenset()) -> ProviderManager:
    from backend.ai.providers.registry.registry import ProviderRegistry

    registry = ProviderRegistry()
    registry.register(_ModelProvider(OPENAI, PRIMARY, probe, ok_models=set(ok_openai)))
    registry.register(_ModelProvider(GEMINI, GEMINI_MODEL, probe, ok_models=set(ok_gemini)))
    return ProviderManager(registry)


def _manual(
    *,
    fallback: bool,
    scope: str | None = None,
    fallbacks: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "mode": "manual",
        "provider": OPENAI,
        "model": PRIMARY,
        "fallback": fallback,
    }
    if scope is not None:
        value["fallback_scope"] = scope
    if fallbacks is not None:
        value["fallbacks"] = list(fallbacks)
    return value


def test_fallback_off_never_switches_model_or_provider():
    probe = _Probe()
    manager = _manager(probe, ok_openai={SECONDARY})
    manager.set_model_candidates(OPENAI, [SECONDARY])
    response = _run(manager.chat(
        [{"role": "user", "content": "hi"}],
        tools=[],
        routing=_manual(
            fallback=False,
            fallbacks=[{"provider": OPENAI, "model": SECONDARY}],
        ),
    ))
    assert response.success is False
    assert probe.calls == [(OPENAI, PRIMARY)]
    evidence = response.metadata["routing"]
    assert evidence["fallback_occurred"] is False
    assert evidence["actual_provider"] == ""


def test_enabled_fallback_uses_shared_pool_not_the_legacy_list():
    probe = _Probe()
    manager = _manager(probe, ok_openai={SECONDARY})
    manager.set_model_candidates(OPENAI, [PRIMARY, SECONDARY])
    response = _run(manager.chat(
        [{"role": "user", "content": "hi"}],
        tools=[],
        routing=_manual(
            fallback=True, scope="cross_provider",
            fallbacks=[{"provider": GEMINI, "model": GEMINI_MODEL}],
        ),
    ))
    assert [pair for pair in probe.calls] == [(OPENAI, PRIMARY), (OPENAI, SECONDARY)]
    evidence = response.metadata["routing"]
    assert evidence["fallback_occurred"] is True
    assert evidence["fallback_reason"] == "request"
    assert "configured_fallbacks" not in evidence
    assert "fallback_scope" not in evidence
    assert [(a["provider"], a["model"], a["outcome"]) for a in evidence["attempts"]] == [
        (OPENAI, PRIMARY, "failed"),
        (OPENAI, SECONDARY, "success"),
    ]


def test_cross_provider_shared_candidate_is_used_without_configured_list():
    probe = _Probe()
    manager = _manager(probe, ok_gemini={GEMINI_MODEL})
    manager.set_model_candidates(GEMINI, [GEMINI_MODEL])
    response = _run(manager.chat(
        [{"role": "user", "content": "hi"}],
        tools=[],
        routing=_manual(
            fallback=True, scope="cross_provider",
            fallbacks=[{"provider": OPENAI, "model": SECONDARY}],
        ),
    ))
    assert response.success is True
    assert probe.calls == [(OPENAI, PRIMARY), (GEMINI, GEMINI_MODEL)]
    evidence = response.metadata["routing"]
    assert (evidence["actual_provider"], evidence["actual_model"]) == (GEMINI, GEMINI_MODEL)
    assert evidence["configured_provider"] == OPENAI
    assert "configured_fallbacks" not in evidence


def test_auto_routing_keeps_the_existing_behaviour():
    probe = _Probe()
    manager = _manager(probe, ok_openai={PRIMARY}, ok_gemini={GEMINI_MODEL})
    response = _run(manager.chat([{"role": "user", "content": "hi"}], tools=[]))
    assert response.success is True
    assert "routing" not in (response.metadata or {})
    # The unconfigured model pool is unchanged: the owner-wide mesh answered.
    assert probe.calls[0][0] == OPENAI


def test_a_structurally_invalid_routing_is_an_honest_failure():
    probe = _Probe()
    manager = _manager(probe, ok_openai={PRIMARY}, ok_gemini={GEMINI_MODEL})
    response = _run(manager.chat(
        [{"role": "user", "content": "hi"}],
        tools=[],
        routing={"mode": "manual", "provider": OPENAI},  # no model
    ))
    assert response.success is False
    assert response.metadata["reason"] == "invalid_model_routing"
    assert probe.calls == []


def test_a_stored_live_only_model_is_attempted_not_called_invalid():
    """A stored pair must not need a transient catalog to be routed."""
    probe = _Probe()
    manager = _manager(probe, ok_openai={"gpt-live-only"})
    response = _run(manager.chat(
        [{"role": "user", "content": "hi"}],
        tools=[],
        routing={"mode": "manual", "provider": OPENAI, "model": "gpt-live-only"},
    ))
    assert response.success is True
    assert probe.calls == [(OPENAI, "gpt-live-only")]


# ── persistence and the edit -> save -> reopen cycle ───────────────────────


def _bio_candidate(routing_value: dict[str, Any] | None = None) -> dict[str, Any]:
    candidate = {
        "label": "bio",
        "schedule_type": "interval",
        "schedule": {"seconds": 600},
        "timezone": "UTC",
        "actions": [{"name": "bio_set_text", "arguments": {"text": ""}}],
        "notification_destination": {"chat_id": CHAT},
        "ai_instruction": "update my bio, with a randomly generated dialogue",
    }
    if routing_value is not None:
        candidate["model_routing"] = routing_value
    return candidate


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_repository_stores_canonical_routing_and_clears_it():
    repo = InMemoryTaskRepository()
    task = _run(repo.create_task(OWNER, _bio_candidate(_manual(
        fallback=True, scope="cross_provider",
        fallbacks=[{"provider": GEMINI, "model": GEMINI_MODEL}],
    ))))
    assert task.model_routing == CANONICAL
    assert "fallbacks" not in task.model_routing

    cleared = _run(repo.update_task(OWNER, task.id, task.version, {"model_routing": {}}))
    assert cleared.model_routing == {}
    # A task that never chose a model stores nothing at all.
    plain = _run(repo.create_task(OWNER, _bio_candidate()))
    assert plain.model_routing == {}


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
            label = getattr(button, "text", "")
            rows.append((str(label), data))
    return rows


def test_edit_round_trip_exposes_only_the_automatic_fallback_toggle(monkeypatch):
    import backend.ai.database.manager as manager_module
    import backend.bot.handlers.taskloom as handler
    from backend.helper import inline_engine

    repo = InMemoryTaskRepository()

    class _Manager:
        task = repo

    monkeypatch.setattr(manager_module, "get_repository_manager", lambda: _Manager())
    inline_engine.set_owner_id(OWNER)
    handler._drafts.clear()
    handler.register(client=None, owner_id=OWNER, tz_str="UTC")
    try:
        task = _run(repo.create_task(OWNER, _bio_candidate()))
        assert task.model_routing == {}

        _run(handler._wizard_panel(None, f"edit:{task.id}"))
        assert handler._draft(OWNER).model_mode == routing.ROUTING_AUTO

        providers = routing.chat_provider_choices()
        openai_index = next(i for i, item in enumerate(providers) if item["name"] == OPENAI)
        openai_models = routing.catalog_models(OPENAI)[: routing.MAX_MODEL_CHOICES]
        primary_index = openai_models.index(PRIMARY)

        _run(handler._wizard_action(None, "set:model_mode:manual", CHAT))
        _run(handler._wizard_action(None, f"set:model_provider:{openai_index}", CHAT))
        _run(handler._wizard_action(None, f"set:model_name:{primary_index}", CHAT))
        _run(handler._wizard_action(None, "set:model_fallback:1", CHAT))

        # Legacy fallback-management callbacks are refused and change nothing.
        for action in (
            "set:model_scope:cross",
            f"set:fb_provider:{openai_index}",
            "set:fb_model:0",
            "set:fb_up:0",
            "set:fb_del:0",
        ):
            _run(handler._wizard_action(None, action, CHAT))
            draft = handler._draft(OWNER)
            assert draft.model_provider == OPENAI
            assert draft.model_name == PRIMARY
            assert draft.fallback_enabled is True
            assert "cannot be selected" in draft.notice

        # The model page renders only the primary selection and the toggle.
        _title, model_body, model_buttons = handler._wizard_render(handler._draft(OWNER))
        rows = _button_rows(model_buttons)
        datas = [data for _text, data in rows]
        texts = [text for text, _data in rows]
        assert any("set:model_fallback:0" in data for data in datas)
        assert not any(
            "fb_" in data or "model_scope" in data or "model_fb_" in data
            for data in datas
        )
        assert "**Automatic Fallback:** On" in model_body
        assert "Add fallback" not in model_body
        assert "Scope:" not in model_body and "Order:" not in model_body
        assert any(label.startswith("Automatic Fallback:") for label in texts)

        # Review derives the SAME canonical routing the candidate stores.
        _run(handler._wizard_action(None, f"step:{STEP_REVIEW}", CHAT))
        _title, review_body, review_buttons = handler._wizard_render(handler._draft(OWNER))
        assert f"{OPENAI}/{PRIMARY}" in review_body
        assert "Automatic Fallback:** On" in review_body
        assert "fallbacks" not in " ".join(d for _t, d in _button_rows(review_buttons))

        # Save through the existing CAS edit path.
        _run(handler._wizard_create(handler._draft(OWNER), CHAT))
        saved = _run(repo.get_task(OWNER, task.id))
        assert saved.model_routing == CANONICAL
        assert "fallbacks" not in saved.model_routing

        # Close and reopen: the editor shows only the persisted toggle.
        handler._drafts.clear()
        _title, body, _buttons = _run(handler._wizard_panel(None, f"edit:{task.id}"))
        reopened = handler._draft(OWNER)
        assert (reopened.model_provider, reopened.model_name) == (OPENAI, PRIMARY)
        assert reopened.fallback_enabled is True
        assert not hasattr(reopened, "fallback_scope")
        assert not hasattr(reopened, "fallback_entries")
        assert f"{OPENAI}/{PRIMARY}" in body
        assert "Automatic Fallback on" in body

        # Disabling Automatic Fallback persists false without touching primary.
        _run(handler._wizard_action(None, "step:model", CHAT))
        _run(handler._wizard_action(None, "set:model_fallback:0", CHAT))
        _run(handler._wizard_action(None, "step:review", CHAT))
        _run(handler._wizard_action(None, "create", CHAT))
        disabled = _run(repo.get_task(OWNER, task.id))
        assert disabled.model_routing == {**CANONICAL, "fallback": False}

        # Reload and switch back to Auto: clears the stored routing.
        _run(handler._wizard_panel(None, f"edit:{task.id}"))
        _run(handler._wizard_action(None, "set:model_mode:auto", CHAT))
        _run(handler._wizard_action(None, "step:review", CHAT))
        _run(handler._wizard_action(None, "create", CHAT))
        cleared = _run(repo.get_task(OWNER, task.id))
        assert cleared.model_routing == {}
    finally:
        handler._drafts.clear()


def test_task_management_edit_never_clears_routing_it_did_not_mention():
    repo = InMemoryTaskRepository()
    task = _run(repo.create_task(OWNER, _bio_candidate(_manual(fallback=False))))
    service = TaskManagementService(repo, OWNER)
    candidate = _bio_candidate()  # no model_routing key at all
    candidate["label"] = "renamed"
    from datetime import datetime, timezone

    updated = _run(service.update_definition(
        task.id, task.version, candidate, datetime.now(timezone.utc)
    ))
    assert updated.model_routing["model"] == PRIMARY


def test_the_model_page_offers_only_primary_catalog_and_fallback_toggle():
    from backend.bot.handlers import taskloom as handler

    draft = _bio_draft(model_mode="manual", model_provider=OPENAI, step=STEP_MODEL)
    handler._store(draft, OWNER)
    try:
        _title, body, buttons = handler._wizard_render(draft, OWNER)
        rows = _button_rows(buttons)
        labels = [text for text, _data in rows]
        datas = [data for _text, data in rows]
        assert f"{OPENAI}/{PRIMARY}" in body or "— none —" in body
        assert any(label.startswith("Auto") for label in labels)
        assert "**Automatic Fallback:** Off" in body
        assert any("set:model_fallback:1" in data for data in datas)
        assert not any(
            "fb_" in data or "model_scope" in data or "model_fb_" in data
            for data in datas
        )
        assert not any("Add fallback" in label for label in labels)
    finally:
        handler._drafts.clear()


def test_the_execution_record_keeps_the_bounded_routing_decision():
    from backend.ai.task_execution import TaskExecutionCoordinator

    evidence = {
        "mode": "manual",
        "configured_provider": OPENAI,
        "configured_model": PRIMARY,
        "actual_provider": GEMINI,
        "actual_model": GEMINI_MODEL,
        "fallback_enabled": True,
        "fallback_occurred": True,
        "fallback_reason": "request",
        "attempts": [
            {"provider": OPENAI, "model": PRIMARY, "outcome": "failed", "category": "request", "reason": "ignored"},
            {"provider": GEMINI, "model": GEMINI_MODEL, "outcome": "success"},
        ],
    }
    record = TaskExecutionCoordinator._routing_metadata(evidence)["model_routing"]
    assert record["configured_provider"] == OPENAI
    assert record["actual_model"] == GEMINI_MODEL
    assert record["fallback_occurred"] is True
    assert record["attempts"][0] == {
        "provider": OPENAI, "model": PRIMARY, "outcome": "failed", "category": "request",
    }
    # The record survives a prepare-ahead round to the execution boundary.
    occurrence = type("Occurrence", (), {"result_metadata": {"model_routing": record}})()
    assert TaskExecutionCoordinator._stored_routing(occurrence) == record
    assert TaskExecutionCoordinator._routing_metadata({}) == {}


def test_unknown_models_cannot_reach_persistence():
    with pytest.raises(TaskCandidateError):
        TaskCandidate.from_untrusted({
            **_bio_candidate(),
            "model_routing": {"mode": "manual", "provider": OPENAI, "model": "not-real"},
        })
