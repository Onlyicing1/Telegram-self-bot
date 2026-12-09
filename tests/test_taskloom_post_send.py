"""Post-send behavior for Taskloom message tasks.

Covered contract:

- ``Keep Message`` builds exactly one ``send_message`` action.
- ``Delete Instantly`` builds ``send_message`` -> durable relative wait of two
  seconds -> ``delete_message_by_id`` whose ``message_id`` and ``chat_id`` are
  exact ``$ref``s to the send action's own recorded output.
- ``Delete After Delay`` keeps the owner's chosen delay and builds the same
  chain.
- The wait is the existing durable one: the occurrence parks on
  ``retry_pending`` + ``retry_at`` computed AFTER the send succeeded, and the
  SAME stored boundary is reused on resume, so the send is not repeated.
- The real ``SendMessageTool`` records the returned message identity and the
  real ``DeleteMessageByIdTool`` never lets an argument redirect deletion to
  another chat.
- Invalid or missing selections fail safely (no task, no delete).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from backend.ai.database.task_repository import InMemoryTaskRepository
from backend.ai.task_candidate import TaskCandidate, TaskCandidateError
from backend.ai.task_contract import (
    MAX_WAIT_AFTER_SECONDS,
    WAIT_AFTER_KEY,
    WAIT_KEY,
    resolve_relative_waits,
)
from backend.ai.task_creation import TaskCreationError, TaskCreationService
from backend.ai.task_execution import TaskExecutionCoordinator
from backend.ai.task_wizard import (
    POST_SEND_DELAY,
    POST_SEND_INSTANT,
    POST_SEND_KEEP,
    TaskDraft,
    TaskWizardError,
    build_candidate,
    draft_from_task,
    parse_delete_delay,
)
from backend.ai.tools.base import PermissionLevel, ToolResult
from backend.ai.tools.context import ToolContext
from backend.ai.tools.delete import DeleteMessageByIdTool
from backend.ai.tools.executor import ToolExecutor
from backend.ai.tools.message import SendMessageTool
from backend.ai.tools.registry import ToolRegistry

OWNER = 6100
CHAT = -1001


def _message_draft(**overrides) -> TaskDraft:
    value = dict(
        action="message",
        content_mode="static",
        text="hello",
        schedule_type="interval",
        interval_minutes=5,
        timezone="UTC",
        step="details",
    )
    value.update(overrides)
    return TaskDraft(**value)


def _candidate(actions, *, label="message"):
    return {
        "label": label,
        "schedule_type": "once",
        "schedule": {"at": "2027-01-01T09:00:00", "timezone": "UTC"},
        "timezone": "UTC",
        "actions": actions,
        "notification_destination": {},
    }


def _task_payload(actions):
    return _candidate(actions)


def _delete_action(delay: int) -> dict:
    return {
        "name": "delete_message_by_id",
        "arguments": {
            "message_id": {"$ref": {"action": 1, "field": "message_id"}},
            "chat_id": {"$ref": {"action": 1, "field": "chat_id"}},
        },
        WAIT_AFTER_KEY: delay,
    }


class _SendDeleteTool:
    permission_level = PermissionLevel.READ_WRITE
    long_running = False
    safe = True
    description = "post-send test tool"
    parameters = {}
    return_type = "object"

    def __init__(self, name, calls, data, fields):
        self.name = name
        self.calls = calls
        self.data = dict(data)
        self.consumable_output_fields = tuple(fields)

    async def execute(self, context, arguments):
        self.calls.append({"name": self.name, "arguments": dict(arguments)})
        return ToolResult(True, "ok", dict(self.data))


def _registry(calls):
    registry = ToolRegistry()
    registry.register(_SendDeleteTool(
        "send_message",
        calls,
        {"text": "hello", "message_id": 777, "chat_id": CHAT},
        ("text", "message_id", "chat_id"),
    ))
    registry.register(_SendDeleteTool(
        "delete_message_by_id", calls, {"message_id": 777, "count": 1},
        ("message_id", "count"),
    ))
    return registry


def _coordinator(repo, registry):
    ctx = ToolContext(None, OWNER, "UTC", extra={"chat_id": CHAT})
    return TaskExecutionCoordinator(repo, ToolExecutor(registry, ctx), OWNER, ctx)


# ── candidate shapes ───────────────────────────────────────────────────────


def test_keep_message_builds_only_the_send_action():
    candidate = build_candidate(_message_draft(post_send=POST_SEND_KEEP))

    assert candidate["actions"] == [
        {"name": "send_message", "arguments": {"text": "hello"}}
    ]
    assert WAIT_AFTER_KEY not in str(candidate["actions"])


def test_delete_instantly_builds_an_exact_two_second_durable_chain():
    candidate = build_candidate(_message_draft(post_send=POST_SEND_INSTANT))

    assert candidate["actions"] == [
        {"name": "send_message", "arguments": {"text": "hello"}},
        _delete_action(2),
    ]
    # The same candidate passes the deterministic boundary the way the
    # natural-language path does.
    validated = TaskCandidate.from_untrusted(candidate)
    assert validated.actions[1] == _delete_action(2)


def test_delete_after_delay_preserves_the_selected_delay():
    candidate = build_candidate(
        _message_draft(post_send=POST_SEND_DELAY, delete_delay_seconds=90)
    )

    assert candidate["actions"][1] == _delete_action(90)
    assert candidate["actions"][1][WAIT_AFTER_KEY] == 90


def test_delete_references_are_exactly_the_send_output_fields():
    candidate = build_candidate(_message_draft(post_send=POST_SEND_INSTANT))
    delete = candidate["actions"][1]

    assert delete["arguments"] == {
        "message_id": {"$ref": {"action": 1, "field": "message_id"}},
        "chat_id": {"$ref": {"action": 1, "field": "chat_id"}},
    }
    assert delete["arguments"]["message_id"]["$ref"] == {
        "action": 1, "field": "message_id"
    }


def test_edit_round_trip_detects_both_delete_modes():
    instant_task = type("Task", (), {
        "actions": [
            {"name": "send_message", "arguments": {"text": "hello"}},
            _delete_action(2),
        ],
        "schedule_type": "interval",
        "schedule": {"seconds": 300},
        "timezone": "UTC",
        "label": "hello",
        "notification_destination": {},
        "ai_instruction": None,
    })()
    delayed_task = type("Task", (), {
        "actions": [
            {"name": "send_message", "arguments": {"text": "hello"}},
            _delete_action(120),
        ],
        "schedule_type": "interval",
        "schedule": {"seconds": 300},
        "timezone": "UTC",
        "label": "hello",
        "notification_destination": {},
        "ai_instruction": None,
    })()

    instant = draft_from_task(instant_task)
    delayed = draft_from_task(delayed_task)

    assert instant.post_send == POST_SEND_INSTANT
    assert instant.delete_delay_seconds == 2
    assert delayed.post_send == POST_SEND_DELAY
    assert delayed.delete_delay_seconds == 120


# ── invalid selections ─────────────────────────────────────────────────────


def test_unknown_behavior_fails_closed():
    with pytest.raises(TaskWizardError, match="choose what happens"):
        build_candidate(_message_draft(post_send="explode"))


def test_delete_after_delay_without_a_delay_fails_closed():
    with pytest.raises(TaskWizardError, match="enter the delete delay"):
        build_candidate(_message_draft(post_send=POST_SEND_DELAY))


@pytest.mark.parametrize("value", ["0", "-1", "abc", "", str(MAX_WAIT_AFTER_SECONDS + 1)])
def test_delete_delay_parser_rejects_out_of_contract_values(value):
    with pytest.raises(TaskWizardError):
        parse_delete_delay(value)


def test_post_send_deletion_is_refused_for_non_message_tasks():
    with pytest.raises(TaskWizardError, match="message tasks only"):
        build_candidate(_message_draft(action="bio", post_send=POST_SEND_INSTANT))


def test_candidate_boundary_rejects_a_relative_wait_on_the_first_action():
    with pytest.raises(TaskCandidateError):
        TaskCandidate.from_untrusted(_candidate([
            {"name": "send_message", "arguments": {"text": "hi"}, WAIT_AFTER_KEY: 2},
        ]))


def test_candidate_boundary_rejects_a_relative_wait_on_top_of_an_absolute_one():
    with pytest.raises(TaskCandidateError):
        TaskCandidate.from_untrusted(_candidate([
            {"name": "send_message", "arguments": {"text": "hi"}},
            {**_delete_action(2), WAIT_KEY: "2027-01-01T09:00:00+00:00"},
        ]))


def test_relative_wait_contract_rejects_contradictions():
    seconds, error = resolve_relative_waits([
        {"name": "send_message", "arguments": {}},
        {**_delete_action(2), WAIT_KEY: "2027-01-01T09:00:00+00:00"},
    ])
    assert seconds == [] and "cannot be combined" in error

    seconds, error = resolve_relative_waits([{**_delete_action(2), WAIT_AFTER_KEY: 2}])
    assert seconds == [] and "action 1" in error

    seconds, error = resolve_relative_waits([
        {"name": "send_message", "arguments": {}},
        _delete_action(0),
    ])
    assert seconds == [] and "must be 1" in error

    seconds, error = resolve_relative_waits([
        {"name": "send_message", "arguments": {}},
        {**_delete_action(2), WAIT_AFTER_KEY: True},
    ])
    assert seconds == [] and "whole number" in error

    seconds, error = resolve_relative_waits([
        {"name": "send_message", "arguments": {}},
        _delete_action(2),
    ])
    assert seconds == [None, 2] and error == ""


# ── creation persists the chain and rejects bad stored shapes ──────────────


@pytest.mark.asyncio
async def test_creation_persists_the_relative_wait_without_an_absolute_boundary():
    repo = InMemoryTaskRepository()
    calls = []
    service = TaskCreationService(repo, OWNER, tool_registry=_registry(calls))
    candidate = _candidate([
        {"name": "send_message", "arguments": {"text": "hello"}},
        _delete_action(2),
    ])

    task = await service.create(candidate, datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc))

    stored = await repo.get_task(OWNER, task.id)
    assert stored.actions[1][WAIT_AFTER_KEY] == 2
    assert WAIT_KEY not in stored.actions[1]
    assert stored.actions[1]["arguments"]["message_id"] == {
        "$ref": {"action": 1, "field": "message_id"}
    }


@pytest.mark.asyncio
async def test_creation_rejects_an_invalid_relative_wait():
    repo = InMemoryTaskRepository()
    service = TaskCreationService(repo, OWNER, tool_registry=_registry([]))
    with pytest.raises(TaskCreationError, match="relative wait"):
        await service.create(_candidate([
            {"name": "send_message", "arguments": {"text": "hello"}},
            {**_delete_action(2), WAIT_AFTER_KEY: 0},
        ]), datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc))


# ── execution: send, park durably, resume, delete exactly that message ─────


@pytest.mark.asyncio
async def test_execution_parks_after_send_then_deletes_that_exact_message():
    repo = InMemoryTaskRepository()
    calls = []
    registry = _registry(calls)
    service = TaskCreationService(repo, OWNER, tool_registry=registry)
    now = datetime.now(timezone.utc)
    task = await service.create(
        _task_payload([
            {"name": "send_message", "arguments": {"text": "hello"}},
            _delete_action(2),
        ]),
        now,
    )
    stored = await repo.get_task(OWNER, task.id)
    await repo.create_occurrence(OWNER, {
        "task_id": task.id,
        "occurrence_key": "post-send",
        "definition_version": stored.version,
        "action_snapshot": stored.actions,
        "scheduled_for": now,
    })
    occurrence = await repo.claim_occurrence(OWNER, task.id, "post-send")
    coordinator = _coordinator(repo, registry)

    first = await coordinator.execute(occurrence, now=now)

    assert first.status == "waiting"
    assert [call["name"] for call in calls] == ["send_message"]
    parked = await repo.get_occurrence(OWNER, task.id, "post-send")
    boundary = parked.error_metadata["waiting_until"]
    boundary_dt = datetime.fromisoformat(boundary.replace("Z", "+00:00"))
    assert parked.status == "retry_pending"
    assert parked.retry_at == boundary_dt
    assert boundary_dt >= now + timedelta(seconds=1.5)
    assert parked.attempt == 1
    assert parked.error_metadata["waiting_action"] == 2
    assert parked.result_metadata["actions"][1]["status"] == "pending"

    claimed = await repo.claim_occurrence(OWNER, task.id, "post-send")
    second = await coordinator.execute(
        claimed, now=boundary_dt + timedelta(milliseconds=10)
    )

    assert second.success, second.error
    assert [call["name"] for call in calls] == ["send_message", "delete_message_by_id"]
    assert calls[1]["arguments"] == {"message_id": 777, "chat_id": CHAT}
    final = await repo.get_occurrence(OWNER, task.id, "post-send")
    assert final.status == "succeeded" and final.attempt == 1
    assert final.result_metadata["actions"][0]["output"]["message_id"] == 777
    assert final.result_metadata["actions"][1]["output"]["message_id"] == 777
    # The stored wait boundary is the one that was parked on, not a fresh one.
    assert final.error_metadata["waiting_until"] == boundary


@pytest.mark.asyncio
async def test_resume_reuses_the_durable_boundary_and_never_repeats_the_send():
    repo = InMemoryTaskRepository()
    calls = []
    registry = _registry(calls)
    service = TaskCreationService(repo, OWNER, tool_registry=registry)
    now = datetime.now(timezone.utc)
    task = await service.create(
        _task_payload([
            {"name": "send_message", "arguments": {"text": "hello"}},
            _delete_action(1),
        ]),
        now,
    )
    stored_task = await repo.get_task(OWNER, task.id)
    await repo.create_occurrence(OWNER, {
        "task_id": task.id,
        "occurrence_key": "reuse",
        "definition_version": stored_task.version,
        "action_snapshot": stored_task.actions,
        "scheduled_for": now,
    })
    occurrence = await repo.claim_occurrence(OWNER, task.id, "reuse")
    coordinator = _coordinator(repo, registry)
    await coordinator.execute(occurrence, now=now)
    parked = await repo.get_occurrence(OWNER, task.id, "reuse")
    first_boundary = parked.error_metadata["waiting_until"]

    # A SECOND early wake must not slide the boundary either.
    claimed = await repo.claim_occurrence(OWNER, task.id, "reuse")
    early = await coordinator.execute(
        claimed,
        now=datetime.fromisoformat(first_boundary.replace("Z", "+00:00"))
        - timedelta(milliseconds=10),
    )
    assert early.status == "waiting"
    again = await repo.get_occurrence(OWNER, task.id, "reuse")
    assert again.error_metadata["waiting_until"] == first_boundary
    assert [call["name"] for call in calls] == ["send_message"]

    claimed = await repo.claim_occurrence(OWNER, task.id, "reuse")
    done = await coordinator.execute(
        claimed,
        now=datetime.fromisoformat(first_boundary.replace("Z", "+00:00"))
        + timedelta(milliseconds=10),
    )
    assert done.success, done.error
    assert [call["name"] for call in calls] == ["send_message", "delete_message_by_id"]


# ── the real send/delete tools expose and verify exact provenance ──────────


@pytest.mark.asyncio
async def test_real_send_tool_records_the_returned_message_id_and_chat():
    class _Telegram:
        async def send_message(self, chat_id, text):
            return {"id": 321, "chat_id": chat_id, "text": text}

    ctx = ToolContext(
        telegram=_Telegram(), owner_id=OWNER, tz_str="UTC", extra={"chat_id": CHAT}
    )
    result = await SendMessageTool(ctx).execute(ctx, {"text": "hello"})

    assert result.success is True
    assert result.data == {"text": "hello", "chat_id": CHAT, "message_id": 321}


@pytest.mark.asyncio
async def test_real_send_tool_never_invents_an_id_when_telegram_omits_it():
    class _Telegram:
        async def send_message(self, chat_id, text):
            return {"text": text}

    ctx = ToolContext(telegram=_Telegram(), owner_id=OWNER, tz_str="UTC")
    result = await SendMessageTool(ctx).execute(ctx, {"text": "hello"})

    assert result.success is True
    assert "message_id" not in result.data


@pytest.mark.asyncio
async def test_real_delete_tool_refuses_a_different_chat_argument():
    ctx = ToolContext(None, OWNER, "UTC", extra={"chat_id": CHAT})
    result = await DeleteMessageByIdTool(ctx).execute(
        ctx, {"message_id": 321, "chat_id": CHAT + 1}
    )

    assert result.success is False
    assert "does not match" in result.message
    assert result.data["count"] == 0


# ── UI: exact buttons, callbacks and feedback ──────────────────────────────


@pytest.fixture()
def wizard(monkeypatch):
    import backend.ai.database.manager as manager
    import backend.bot.handlers.taskloom as handler
    from backend.helper import inline_engine

    repo = InMemoryTaskRepository()

    class _Manager:
        task = repo

    monkeypatch.setattr(manager, "get_repository_manager", lambda: _Manager())
    inline_engine.set_owner_id(OWNER)
    handler._drafts.clear()
    handler.register(client=None, owner_id=OWNER, tz_str="UTC")
    yield handler, repo
    handler._drafts.clear()


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _pairs(buttons):
    pairs = []
    for row in buttons or []:
        for button in (row if isinstance(row, list) else [row]):
            raw = getattr(button, "data", button)
            data = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            pairs.append((str(getattr(button, "text", "")), data))
    return pairs


def test_message_details_show_the_exact_behavior_buttons(wizard):
    handler, _repo = wizard
    from backend.helper import panels

    assert panels.get_input("taskloom_new", "delay") is not None
    draft = _message_draft()
    handler._store(draft)

    _title, body, buttons = handler._wizard_render(draft)
    pairs = _pairs(buttons)
    labels = [label for label, _data in pairs]

    assert "**After send:** Keep Message" in body
    for label in ("Keep Message", "Delete Instantly", "Delete After Delay"):
        assert label in labels
    assert (
        "Delete Instantly", "action:taskloom_wizard:set:post_send:instant"
    ) in pairs
    assert (
        "Delete After Delay", "action:taskloom_wizard:set:post_send:delay"
    ) in pairs
    assert (
        "Keep Message", "action:taskloom_wizard:set:post_send:keep"
    ) in pairs
    assert "Set delete delay…" not in labels


def test_each_button_callback_selects_the_right_behavior(wizard):
    handler, _repo = wizard
    handler._store(_message_draft())

    _run(handler._wizard_action(None, "set:post_send:instant", 1))
    assert handler._draft(OWNER).post_send == POST_SEND_INSTANT
    assert handler._draft(OWNER).delete_delay_seconds == 2

    # Switching from Instantly keeps the visible 2-second seed; the owner can
    # replace it with the explicit delay input before review.
    _run(handler._wizard_action(None, "set:post_send:delay", 1))
    assert handler._draft(OWNER).post_send == POST_SEND_DELAY
    assert handler._draft(OWNER).delete_delay_seconds == 2

    _run(handler._wizard_action(None, "set:post_send:keep", 1))
    assert handler._draft(OWNER).post_send == POST_SEND_KEEP
    assert handler._draft(OWNER).delete_delay_seconds is None


def test_invalid_or_missing_selection_fails_safely(wizard):
    handler, _repo = wizard
    handler._store(_message_draft())

    _run(handler._wizard_action(None, "set:post_send:bogus", 1))
    draft = handler._draft(OWNER)
    assert draft.post_send == POST_SEND_KEEP
    assert draft.notice.startswith("×")

    # A delay selection with no value stays unset and cannot build a task.
    _run(handler._wizard_action(None, "set:post_send:delay", 1))
    with pytest.raises(TaskWizardError):
        build_candidate(handler._draft(OWNER))


def test_delay_input_sets_the_behavior_and_shows_feedback(wizard):
    handler, _repo = wizard
    handler._store(_message_draft(post_send=POST_SEND_DELAY))

    _run(handler._wizard_input_handler("delay")("45", 1, 2, 0, 0))

    draft = handler._draft(OWNER)
    assert draft.post_send == POST_SEND_DELAY
    assert draft.delete_delay_seconds == 45
    _title, body, buttons = handler._wizard_render(draft)
    assert "**After send:** Delete after 45 seconds" in body
    assert ("Set delete delay…", "input:taskloom_new:delay") in _pairs(buttons)


def test_delay_input_rejects_invalid_values_without_changing_the_draft(wizard):
    handler, _repo = wizard
    handler._store(_message_draft(post_send=POST_SEND_DELAY, delete_delay_seconds=30))

    _run(handler._wizard_input_handler("delay")("0", 1, 2, 0, 0))

    draft = handler._draft(OWNER)
    assert draft.delete_delay_seconds == 30
    assert draft.notice.startswith("×")


def test_review_and_edit_hub_show_the_selected_behavior(wizard):
    handler, repo = wizard
    handler._store(_message_draft(
        post_send=POST_SEND_INSTANT, step=handler.STEP_REVIEW
    ))
    _title, body, _buttons = handler._wizard_render(handler._draft(OWNER))
    assert "**After send:** Delete after 2 seconds" in body

    draft = handler._draft(OWNER)
    candidate = build_candidate(draft)
    task = _run(repo.create_task(OWNER, {
        "label": "hello",
        "schedule_type": "interval",
        "schedule": {"seconds": 300},
        "timezone": "UTC",
        "actions": candidate["actions"],
        "notification_destination": {"chat_id": CHAT},
    }))
    _title, body, _buttons = _run(handler._wizard_panel(None, f"edit:{task.id}"))
    assert "**After send:** Delete after 2 seconds" in body
    assert handler._draft(OWNER).post_send == POST_SEND_INSTANT


def test_switch_action_resets_the_behavior(wizard):
    handler, _repo = wizard
    handler._store(_message_draft(post_send=POST_SEND_INSTANT))

    _run(handler._wizard_action(None, "set:action:bio", 1))

    assert handler._draft(OWNER).post_send == POST_SEND_KEEP
    assert handler._draft(OWNER).delete_delay_seconds is None
