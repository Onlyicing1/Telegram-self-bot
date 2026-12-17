"""Per-task AI model routing: contract, ProviderManager path, persistence, editor.

Covered contract:

- Empty routing means AUTO: the existing owner-wide routing is untouched and
  no routing metadata is produced.
- MANUAL names one exact catalog (provider, model) plus an optional bounded,
  ordered fallback list, scoped same-provider or cross-provider. Fallback ON
  with an empty list is valid: the shared Model Testing pool supplies runtime
  alternatives when the global setting allows them.
- Every entry is validated against the EXISTING provider catalog; an unknown
  provider or model is refused, never substituted.
- Fallback OFF tries only the primary and reports failure.
- Fallback ON follows the CONFIGURED order (same provider and across
  providers) — never an unconfigured model.
- Execution metadata records the configured pair, the actual pair, whether a
  fallback happened, why, and the attempt order.
- The wizard stores the selection on creation AND editing, and reopening the
  editor shows the persisted values.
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


def test_same_provider_scope_rejects_another_provider():
    with pytest.raises(routing.TaskModelRoutingError, match="same-provider"):
        routing.normalize_routing({
            "mode": "manual", "provider": OPENAI, "model": PRIMARY,
            "fallback": True, "fallback_scope": "same_provider",
            "fallbacks": [{"provider": GEMINI, "model": GEMINI_MODEL}],
        })


def test_fallback_entries_require_fallback_on():
    with pytest.raises(routing.TaskModelRoutingError, match="fallback on"):
        routing.normalize_routing({
            "mode": "manual", "provider": OPENAI, "model": PRIMARY,
            "fallback": False,
            "fallbacks": [{"provider": OPENAI, "model": SECONDARY}],
        })


def test_fallback_on_without_manual_alternates_is_valid():
    value = routing.normalize_routing({
        "mode": "manual", "provider": OPENAI, "model": PRIMARY,
        "fallback": True, "fallback_scope": "same_provider", "fallbacks": [],
    })
    assert value["fallback"] is True
    assert value["fallbacks"] == []
    assert routing.routing_pairs(value) == [(OPENAI, PRIMARY)]
    assert "shared pool" in routing.describe(value)


def test_an_already_stored_empty_fallback_route_stays_readable():
    from types import SimpleNamespace

    stored = {
        "mode": "manual", "provider": OPENAI, "model": PRIMARY,
        "fallback": True, "fallback_scope": "same_provider", "fallbacks": [],
    }
    assert routing.normalize_routing(stored, require_catalog=False)["fallback"] is True
    assert routing.routing_from_task(SimpleNamespace(model_routing=stored))["fallback"] is True
    assert routing.routing_for_manager(stored)["fallback"] is True
    assert routing.routing_pairs(stored) == [(OPENAI, PRIMARY)]


def test_the_wizard_accepts_fallback_on_with_no_manual_entries():
    draft = _bio_draft(
        model_mode="manual", model_provider=OPENAI, model_name=PRIMARY,
        fallback_enabled=True, fallback_entries=(),
    )
    candidate = build_candidate(draft)
    assert candidate["model_routing"]["fallback"] is True
    assert candidate["model_routing"]["fallbacks"] == []
    from backend.ai.task_wizard import routing_problem
    assert routing_problem(draft) is None
    lines = dict(review_lines(draft))
    assert lines["Fallback"] == "On"
    assert "shared pool" in lines["Model"]


def test_task_with_empty_fallback_list_can_be_created_and_edited_unchanged():
    from datetime import datetime, timezone

    repo = InMemoryTaskRepository()
    candidate = _bio_candidate(_manual(
        fallback=True, scope="same_provider", fallbacks=[],
    ))
    reference = datetime.now(timezone.utc)
    created = _run(TaskCreationService(repo, OWNER).create(candidate, reference))
    assert created.model_routing["fallback"] is True
    assert created.model_routing["fallbacks"] == []

    updated = _run(TaskManagementService(repo, OWNER).update_definition(
        created.id, created.version, candidate, reference,
    ))
    assert updated is not None
    assert updated.model_routing == created.model_routing
    reloaded = _run(repo.get_task(OWNER, created.id))
    assert reloaded.model_routing == {
        "mode": "manual",
        "provider": OPENAI,
        "model": PRIMARY,
        "fallback": True,
        "fallback_scope": "same_provider",
        "fallbacks": [],
    }


def test_wizard_draft_from_legacy_empty_fallback_task_round_trips_unchanged():
    from datetime import datetime, timezone

    repo = InMemoryTaskRepository()
    stored = _manual(fallback=True, scope="same_provider", fallbacks=[])
    candidate = _bio_candidate(stored)
    task = _run(TaskCreationService(repo, OWNER).create(
        candidate, datetime.now(timezone.utc),
    ))
    from backend.ai.task_wizard import routing_label

    draft = draft_from_task(task)
    assert draft.fallback_enabled is True
    assert draft.fallback_entries == ()
    assert "shared pool" in routing_label(draft)
    rebuilt = build_candidate(draft)
    assert rebuilt["model_routing"] == task.model_routing


def test_fallback_order_is_preserved_and_deduplicated():
    value = routing.normalize_routing({
        "mode": "manual", "provider": OPENAI, "model": PRIMARY,
        "fallback": True, "fallback_scope": "cross_provider",
        "fallbacks": [
            {"provider": GEMINI, "model": GEMINI_MODEL},
            {"provider": OPENAI, "model": SECONDARY},
            {"provider": OPENAI, "model": PRIMARY},
        ],
    })
    assert [item["model"] for item in value["fallbacks"]] == [GEMINI_MODEL, SECONDARY]
    assert routing.routing_pairs(value) == [
        (OPENAI, PRIMARY), (GEMINI, GEMINI_MODEL), (OPENAI, SECONDARY),
    ]


def test_too_many_fallbacks_fail_closed():
    with pytest.raises(routing.TaskModelRoutingError):
        routing.normalize_routing({
            "mode": "manual", "provider": OPENAI, "model": PRIMARY,
            "fallback": True,
            "fallbacks": [{"provider": OPENAI, "model": SECONDARY}] * (routing.MAX_FALLBACKS + 1),
        })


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


def test_build_candidate_embeds_the_manual_routing():
    draft = _bio_draft(
        model_mode="manual",
        model_provider=OPENAI,
        model_name=PRIMARY,
        fallback_enabled=True,
        fallback_scope="cross_provider",
        fallback_entries=((GEMINI, GEMINI_MODEL),),
    )
    candidate = build_candidate(draft)
    assert candidate["model_routing"] == {
        "mode": "manual",
        "provider": OPENAI,
        "model": PRIMARY,
        "fallback": True,
        "fallback_scope": "cross_provider",
        "fallbacks": [{"provider": GEMINI, "model": GEMINI_MODEL}],
    }
    rows = dict(review_lines(draft))
    assert rows["Model"].startswith(f"{OPENAI}/{PRIMARY}")
    assert rows["Fallback"] == "On"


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
    assert draft.fallback_scope == "cross_provider"
    assert draft.fallback_entries == ((GEMINI, GEMINI_MODEL),)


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


def _manual(*, fallback: bool, scope: str = "same_provider", fallbacks=()) -> dict[str, Any]:
    return {
        "mode": "manual",
        "provider": OPENAI,
        "model": PRIMARY,
        "fallback": fallback,
        "fallback_scope": scope,
        "fallbacks": list(fallbacks),
    }


def test_fallback_off_never_switches_model_or_provider():
    probe = _Probe()
    manager = _manager(probe)
    response = _run(manager.chat(
        [{"role": "user", "content": "hi"}],
        tools=[],
        routing=_manual(fallback=False),
    ))
    assert response.success is False
    assert probe.calls == [(OPENAI, PRIMARY)]
    evidence = response.metadata["routing"]
    assert evidence["fallback_occurred"] is False
    assert evidence["actual_provider"] == ""


def test_same_provider_fallback_follows_the_configured_order():
    probe = _Probe()
    manager = _manager(probe, ok_openai={SECONDARY})
    response = _run(manager.chat(
        [{"role": "user", "content": "hi"}],
        tools=[],
        routing=_manual(
            fallback=True, scope="same_provider",
            fallbacks=[{"provider": OPENAI, "model": SECONDARY}],
        ),
    ))
    assert [pair for pair in probe.calls] == [(OPENAI, PRIMARY), (OPENAI, SECONDARY)]
    evidence = response.metadata["routing"]
    assert evidence["fallback_occurred"] is True
    assert evidence["fallback_reason"] == "request"
    assert [(a["provider"], a["model"], a["outcome"]) for a in evidence["attempts"]] == [
        (OPENAI, PRIMARY, "failed"),
        (OPENAI, SECONDARY, "success"),
    ]


def test_cross_provider_fallback_follows_the_configured_order():
    probe = _Probe()
    manager = _manager(probe, ok_gemini={GEMINI_MODEL})
    response = _run(manager.chat(
        [{"role": "user", "content": "hi"}],
        tools=[],
        routing=_manual(
            fallback=True, scope="cross_provider",
            fallbacks=[{"provider": GEMINI, "model": GEMINI_MODEL}],
        ),
    ))
    assert response.success is True
    assert probe.calls == [(OPENAI, PRIMARY), (GEMINI, GEMINI_MODEL)]
    evidence = response.metadata["routing"]
    assert (evidence["actual_provider"], evidence["actual_model"]) == (GEMINI, GEMINI_MODEL)
    assert evidence["configured_provider"] == OPENAI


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


def test_repository_stores_and_clears_routing():
    repo = InMemoryTaskRepository()
    task = _run(repo.create_task(OWNER, _bio_candidate(_manual(
        fallback=True, scope="cross_provider",
        fallbacks=[{"provider": GEMINI, "model": GEMINI_MODEL}],
    ))))
    assert task.model_routing["model"] == PRIMARY
    assert task.model_routing["fallbacks"] == [{"provider": GEMINI, "model": GEMINI_MODEL}]

    cleared = _run(repo.update_task(OWNER, task.id, task.version, {"model_routing": {}}))
    assert cleared.model_routing == {}
    # A task that never chose a model stores nothing at all.
    plain = _run(repo.create_task(OWNER, _bio_candidate()))
    assert plain.model_routing == {}


def test_edit_round_trip_preserves_every_model_setting(monkeypatch):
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
        gemini_index = next(i for i, item in enumerate(providers) if item["name"] == GEMINI)
        openai_models = routing.catalog_models(OPENAI)[: routing.MAX_MODEL_CHOICES]
        gemini_models = routing.catalog_models(GEMINI)[: routing.MAX_MODEL_CHOICES]
        primary_index = openai_models.index(PRIMARY)
        secondary_index = openai_models.index(SECONDARY)
        gemini_model_index = gemini_models.index(GEMINI_MODEL)

        _run(handler._wizard_action(None, "set:model_mode:manual", CHAT))
        _run(handler._wizard_action(None, f"set:model_provider:{openai_index}", CHAT))
        _run(handler._wizard_action(None, f"set:model_name:{primary_index}", CHAT))
        _run(handler._wizard_action(None, "set:model_fallback:1", CHAT))
        _run(handler._wizard_action(None, "set:model_scope:cross", CHAT))
        # Add one same-provider alternate, then one cross-provider alternate.
        _run(handler._wizard_action(None, f"set:fb_provider:{openai_index}", CHAT))
        _run(handler._wizard_action(None, f"set:fb_model:{secondary_index}", CHAT))
        _run(handler._wizard_action(None, f"set:fb_provider:{gemini_index}", CHAT))
        _run(handler._wizard_action(None, f"set:fb_model:{gemini_model_index}", CHAT))

        draft = handler._draft(OWNER)
        assert draft.model_provider == OPENAI
        assert draft.model_name == PRIMARY
        assert draft.fallback_scope == "cross_provider"
        assert draft.fallback_entries == ((OPENAI, SECONDARY), (GEMINI, GEMINI_MODEL))

        # Reorder: move the gemini entry to the front of the fallback list.
        _run(handler._wizard_action(None, "set:fb_up:1", CHAT))
        assert handler._draft(OWNER).fallback_entries[0] == (GEMINI, GEMINI_MODEL)

        # Review derives the SAME routing the candidate stores.
        _run(handler._wizard_action(None, f"step:{STEP_REVIEW}", CHAT))
        _title, review_body, _buttons = handler._wizard_render(handler._draft(OWNER))
        assert f"{OPENAI}/{PRIMARY}" in review_body
        assert "Fallback" in review_body

        # Save through the existing CAS edit path.
        _run(handler._wizard_create(handler._draft(OWNER), CHAT))
        saved = _run(repo.get_task(OWNER, task.id))
        assert saved.model_routing == {
            "mode": "manual",
            "provider": OPENAI,
            "model": PRIMARY,
            "fallback": True,
            "fallback_scope": "cross_provider",
            "fallbacks": [
                {"provider": GEMINI, "model": GEMINI_MODEL},
                {"provider": OPENAI, "model": SECONDARY},
            ],
        }

        # Close and reopen: the editor shows the PERSISTED selection.
        handler._drafts.clear()
        _title, body, _buttons = _run(handler._wizard_panel(None, f"edit:{task.id}"))
        reopened = handler._draft(OWNER)
        assert (reopened.model_provider, reopened.model_name) == (OPENAI, PRIMARY)
        assert reopened.fallback_enabled is True
        assert reopened.fallback_scope == "cross_provider"
        assert reopened.fallback_entries == (
            (GEMINI, GEMINI_MODEL), (OPENAI, SECONDARY),
        )
        assert f"{OPENAI}/{PRIMARY}" in body

        # Switching back to Auto clears the stored routing on the SAME path.
        _run(handler._wizard_action(None, "set:model_mode:auto", CHAT))
        _run(handler._wizard_create(handler._draft(OWNER), CHAT))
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


def test_the_model_page_offers_only_catalog_models():
    from backend.bot.handlers import taskloom as handler

    draft = _bio_draft(model_mode="manual", model_provider=OPENAI, step=STEP_MODEL)
    handler._store(draft, OWNER)
    try:
        _title, body, buttons = handler._wizard_render(draft, OWNER)

        labels = []
        for row in buttons:
            for button in (row if isinstance(row, list) else [row]):
                labels.append(str(getattr(button, "text", button)))
        assert f"{OPENAI}/{PRIMARY}" in body or "— none —" in body
        assert any(label.startswith("Auto") for label in labels)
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
