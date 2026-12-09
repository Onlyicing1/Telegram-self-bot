"""Deterministic multi-step workflow: send → exact id → durable wait → delete.

The product contract under test:

  * an ordered chain executes strictly in order through the ONE ToolExecutor;
  * a later action consumes an EARLIER action's declared output through the
    existing ``$ref`` contract, so the delete targets the EXACT message id the
    send produced (never a search, never a guess);
  * a relative wait is resolved once, persisted as an absolute instant, and a
    restart resumes the remainder of the SAME wait instead of starting again;
  * a side effect whose result cannot be recorded is reported as ``uncertain``
    and is never retried, so a Telegram message cannot be sent twice;
  * creation and execution bounds (action count, argument/output size, wait
    range) and owner isolation are unchanged.

These are UNIT tests with realistic Telethon-shaped doubles (a fake Telegram
API returning the serialized message dict). No live Telegram call is made.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from backend.ai.database.task_repository import (
    OCCURRENCE_STATUSES,
    InMemoryTaskRepository,
)
from backend.ai.task_candidate import MAX_ACTIONS, TaskCandidate, TaskCandidateError
from backend.ai.task_contract import (
    ACTION_RUN_STATUSES,
    MAX_WAIT_SECONDS,
    resolve_action_waits,
    resolve_relative_waits,
)
from backend.ai.task_creation import TaskCreationError, TaskCreationService
from backend.ai.task_execution import TaskExecutionCoordinator
from backend.ai.task_scheduler import TaskScheduler
from backend.ai.task_wizard import (
    POST_SEND_DELAY,
    STATIC_MODE,
    TaskDraft,
    TaskWizardError,
    build_candidate,
    draft_from_task,
    review_lines,
)
from backend.ai.tools.base import PermissionLevel, ToolResult
from backend.ai.tools.context import ToolContext
from backend.ai.tools.executor import ToolExecutor
from backend.ai.tools.message import SendMessageTool
from backend.ai.tools.registry import ToolRegistry

OWNER = 4242
OTHER_OWNER = 999
CHAT = -100123
TEXT = "hello from the workflow"
NOW = datetime(2026, 9, 26, 12, 0, tzinfo=timezone.utc)
WAIT_SECONDS = 120
BOUNDARY = NOW + timedelta(seconds=WAIT_SECONDS)


class FakeTelegramAPI:
    """The TelegramAPI facade, recording every call it receives."""

    def __init__(self, *, sent_id: int | None = 501, error: BaseException | None = None):
        self.sent_id = sent_id
        self.error = error
        self.sends: list[tuple[int, str]] = []

    async def send_message(self, chat_id, text):
        self.sends.append((chat_id, text))
        if self.error is not None:
            raise self.error
        if self.sent_id is None:
            return {"chat_id": chat_id}
        return {"id": int(self.sent_id), "chat_id": chat_id}


class MutableClock:
    def __init__(self, value: datetime):
        self.value = value

    def __call__(self) -> datetime:
        return self.value


class SlowSendTelegramAPI(FakeTelegramAPI):
    """A send that takes wall-clock time before it returns its message id."""

    def __init__(self, clock: MutableClock, **kwargs):
        super().__init__(**kwargs)
        self.clock = clock

    async def send_message(self, chat_id, text):
        result = await super().send_message(chat_id, text)
        self.clock.value += timedelta(seconds=45)
        return result


class RecordingDeleteTool:
    """A registered single-target delete double (the real one is covered by
    ``tests/test_task_durable_delete.py``); it proves the id it receives."""

    name = "delete_message_by_id"
    permission_level = PermissionLevel.READ_WRITE
    long_running = False
    safe = False
    non_idempotent = False
    description = "delete one message by id"
    parameters = {"message_id": {"type": "integer"}}
    return_type = "count"
    required_arguments = ("message_id",)
    consumable_output_fields = ()

    def __init__(self):
        self.calls: list[dict] = []

    async def execute(self, context, arguments):
        self.calls.append(dict(arguments))
        return ToolResult(True, "deleted", {"count": 1})


class CountingExecutor(ToolExecutor):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.batches: list[list[dict]] = []

    async def execute_calls(self, tool_calls, **kwargs):
        self.batches.append([dict(call) for call in tool_calls])
        return await super().execute_calls(tool_calls, **kwargs)


class LosingProgressRepository(InMemoryTaskRepository):
    """The durable write after a successful send is lost once."""

    def __init__(self):
        super().__init__()
        self.lose_success_write = False

    async def transition_occurrence(self, owner_id, task_id, key, status, *, current=None, **updates):
        metadata = updates.get("result_metadata")
        runs = metadata.get("actions") if isinstance(metadata, dict) else None
        if self.lose_success_write and any(
            isinstance(run, dict) and run.get("status") == "succeeded"
            for run in (runs or [])
        ):
            raise RuntimeError("durable write lost")
        return await super().transition_occurrence(
            owner_id, task_id, key, status, current=current, **updates
        )


def _send(text=TEXT):
    return {"name": "send_message", "arguments": {"text": text}}


def _delete(*, seconds=WAIT_SECONDS, ref_action=1, field="message_id", name="delete_message_by_id"):
    return {
        "name": name,
        "arguments": {"message_id": {"$ref": {"action": ref_action, "field": field}}},
        "not_before_seconds": seconds,
    }


def _payload(actions, *, label="workflow"):
    return {
        "label": label,
        "schedule_type": "once",
        "schedule": {"at": "2027-01-01T09:00:00", "timezone": "UTC"},
        "timezone": "UTC",
        "actions": actions,
        "notification_destination": {"chat_id": CHAT},
    }


async def _start(repo, actions, *, key="k"):
    task = await repo.create_task(OWNER, _payload(actions))
    await repo.create_occurrence(OWNER, {
        "task_id": task.id,
        "occurrence_key": key,
        "definition_version": task.version,
        "action_snapshot": actions,
        "scheduled_for": NOW,
    })
    claimed = await repo.claim_occurrence(OWNER, task.id, key)
    return task, claimed


def _coordinator(repo, telegram, delete, *, owner=OWNER, factory=CountingExecutor, clock=None):
    ctx = ToolContext(telegram=telegram, owner_id=owner, tz_str="UTC")
    registry = ToolRegistry()
    registry.register(SendMessageTool(ctx))
    registry.register(delete)
    executor = factory(registry, ctx)
    return (
        TaskExecutionCoordinator(
            repo, executor, owner, ctx, clock=clock or (lambda: NOW)
        ),
        executor,
    )


# ── 1. The send exposes ONLY the exact message identity ─────────────────────


@pytest.mark.asyncio
async def test_send_records_only_the_message_id_and_destination():
    telegram = FakeTelegramAPI(sent_id=777)
    ctx = ToolContext(
        telegram=telegram, owner_id=OWNER, tz_str="UTC", extra={"chat_id": CHAT}
    )
    tool = SendMessageTool(ctx)

    result = await tool.execute(ctx, {"text": TEXT})

    assert result.success is True
    assert result.data == {"message_id": 777, "chat_id": CHAT}
    # No Telethon object, no entities, no media, no duplicated text.
    assert set(result.data) == {"message_id", "chat_id"}
    assert telegram.sends == [(CHAT, TEXT)]
    assert tool.consumable_output_fields == ("message_id", "chat_id")
    assert tool.non_idempotent is True


@pytest.mark.asyncio
async def test_send_without_an_id_never_invents_one():
    telegram = FakeTelegramAPI(sent_id=None)
    ctx = ToolContext(
        telegram=telegram, owner_id=OWNER, tz_str="UTC", extra={"chat_id": CHAT}
    )
    result = await SendMessageTool(ctx).execute(ctx, {"text": TEXT})

    assert result.success is True  # the message WAS sent
    assert result.data == {"chat_id": CHAT}
    assert "message_id" not in result.data


# ── 2. Ordered execution and the send → wait → delete hand-off ──────────────


@pytest.mark.asyncio
async def test_send_then_wait_then_delete_uses_the_exact_message_id():
    repo = InMemoryTaskRepository()
    telegram = FakeTelegramAPI(sent_id=501)
    delete = RecordingDeleteTool()
    coordinator, executor = _coordinator(repo, telegram, delete)
    task, claimed = await _start(repo, [_send(), _delete()])

    first = await coordinator.execute(claimed, now=NOW)

    assert first.status == "waiting"
    assert telegram.sends == [(CHAT, TEXT)]
    assert delete.calls == []
    parked = await repo.get_occurrence(OWNER, task.id, "k")
    assert parked.status == "retry_pending"
    assert parked.retry_at == BOUNDARY
    assert parked.result_metadata["waiting_action"] == 2
    assert parked.result_metadata["waiting_until"] == BOUNDARY.isoformat()
    assert [(run["position"], run["status"]) for run in parked.result_metadata["actions"]] == [
        (1, "succeeded"), (2, "pending"),
    ]

    resumed = await repo.claim_occurrence(OWNER, task.id, "k")
    second = await coordinator.execute(resumed, now=BOUNDARY + timedelta(seconds=1))

    assert second.status == "succeeded"
    assert delete.calls == [{"message_id": 501}]
    # The send ran EXACTLY once across the whole workflow.
    assert telegram.sends == [(CHAT, TEXT)]
    stored = await repo.get_occurrence(OWNER, task.id, "k")
    assert stored.status == "succeeded"
    assert stored.result_metadata["terminal_status"] == "succeeded"
    assert [run["status"] for run in stored.result_metadata["actions"]] == [
        "succeeded", "succeeded",
    ]
    # Two actions, two executor batches, in order.
    assert [batch[0]["name"] for batch in executor.batches] == [
        "send_message", "delete_message_by_id",
    ]


@pytest.mark.asyncio
async def test_a_restart_resumes_the_same_wait_instead_of_waiting_again():
    repo = InMemoryTaskRepository()
    telegram = FakeTelegramAPI(sent_id=501)
    delete = RecordingDeleteTool()
    coordinator, _ = _coordinator(repo, telegram, delete)
    task, claimed = await _start(repo, [_send(), _delete()])
    await coordinator.execute(claimed, now=NOW)

    # A fresh read is what a restarted process sees: the durable row only.
    restarted = await repo.get_occurrence(OWNER, task.id, "k")
    assert restarted.result_metadata["waiting_until"] == BOUNDARY.isoformat()

    # Woken EARLY (30s in): the persisted absolute instant is reused, so the
    # remainder of the SAME wait is served — no fresh two-minute wait.
    early = await repo.claim_occurrence(OWNER, task.id, "k")
    result = await coordinator.execute(early, now=NOW + timedelta(seconds=30))

    assert result.status == "waiting"
    assert delete.calls == []
    still = await repo.get_occurrence(OWNER, task.id, "k")
    assert still.retry_at == BOUNDARY
    assert still.result_metadata["waiting_until"] == BOUNDARY.isoformat()

    # Woken after the boundary: the delete runs with the recorded id.
    due = await repo.claim_occurrence(OWNER, task.id, "k")
    done = await coordinator.execute(due, now=BOUNDARY + timedelta(seconds=1))
    assert done.status == "succeeded"
    assert delete.calls == [{"message_id": 501}]
    assert telegram.sends == [(CHAT, TEXT)]


@pytest.mark.asyncio
async def test_a_completed_send_is_never_replayed_on_a_retry():
    repo = InMemoryTaskRepository()
    telegram = FakeTelegramAPI(sent_id=501)
    delete = RecordingDeleteTool()
    coordinator, _ = _coordinator(repo, telegram, delete)
    task, claimed = await _start(repo, [_send(), _delete()])
    await coordinator.execute(claimed, now=NOW)

    # Simulate the retry path: the same occurrence is claimed and executed
    # again. Action 1 is durably succeeded, so it is skipped, not re-sent.
    resumed = await repo.claim_occurrence(OWNER, task.id, "k")
    await coordinator.execute(resumed, now=BOUNDARY + timedelta(seconds=1))

    assert telegram.sends == [(CHAT, TEXT)]
    assert delete.calls == [{"message_id": 501}]


@pytest.mark.asyncio
async def test_a_relative_wait_starts_after_the_send_completes():
    repo = InMemoryTaskRepository()
    clock = MutableClock(NOW)
    telegram = SlowSendTelegramAPI(clock, sent_id=501)
    delete = RecordingDeleteTool()
    coordinator, _ = _coordinator(repo, telegram, delete, clock=clock)
    task, claimed = await _start(repo, [_send(), _delete()])

    first = await coordinator.execute(claimed, now=NOW)

    assert first.status == "waiting"
    parked = await repo.get_occurrence(OWNER, task.id, "k")
    # The send took 45s, so the two-minute wait ends at NOW+165 — never at
    # NOW+120, which would give only 75 seconds after the send completed.
    assert parked.retry_at == NOW + timedelta(seconds=45 + WAIT_SECONDS)
    assert parked.retry_at > BOUNDARY
    assert parked.result_metadata["waiting_until"] == parked.retry_at.isoformat()


@pytest.mark.asyncio
async def test_wait_parks_use_no_attempt_and_never_replay_the_send():
    repo = InMemoryTaskRepository()
    telegram = FakeTelegramAPI(sent_id=501)
    delete = RecordingDeleteTool()
    coordinator, _ = _coordinator(repo, telegram, delete)
    task, claimed = await _start(repo, [_send(), _delete()])

    assert (await coordinator.execute(claimed, now=NOW)).status == "waiting"

    # Three early wakes are three durable claims. A wait is not a failure:
    # each one re-parks on the SAME instant, spends no attempt, and the
    # succeeded send is skipped rather than repeated.
    for seconds in (10, 20, 30):
        again = await repo.claim_occurrence(OWNER, task.id, "k")
        assert (
            await coordinator.execute(again, now=NOW + timedelta(seconds=seconds))
        ).status == "waiting"
        parked = await repo.get_occurrence(OWNER, task.id, "k")
        assert parked.status == "retry_pending"
        assert parked.retry_at == BOUNDARY
        assert parked.attempt == 1
        assert parked.error_metadata.get("error_class") is None
        assert telegram.sends == [(CHAT, TEXT)]

    due = await repo.claim_occurrence(OWNER, task.id, "k")
    done = await coordinator.execute(due, now=BOUNDARY + timedelta(seconds=1))

    assert done.status == "succeeded"
    assert telegram.sends == [(CHAT, TEXT)]
    assert delete.calls == [{"message_id": 501}]
    stored = await repo.get_occurrence(OWNER, task.id, "k")
    assert stored.attempt == 1  # the whole workflow used one attempt


@pytest.mark.asyncio
async def test_the_scheduler_serves_a_relative_wait_without_spending_an_attempt():
    repo = InMemoryTaskRepository()
    telegram = FakeTelegramAPI(sent_id=501)
    delete = RecordingDeleteTool()
    coordinator, _ = _coordinator(repo, telegram, delete)
    task, claimed = await _start(repo, [_send(), _delete()])
    await coordinator.execute(claimed, now=NOW)
    sends_after_park = list(telegram.sends)

    scheduler = TaskScheduler(repo, OWNER, coordinator, outcome_notifier=None)
    # An early wake is not a failure retry: it does not touch the occurrence.
    assert await scheduler.run_once(now=NOW + timedelta(seconds=30)) == 0
    parked = await repo.get_occurrence(OWNER, task.id, "k")
    assert parked.status == "retry_pending" and parked.attempt == 1
    assert parked.error_metadata.get("error_class") is None
    assert telegram.sends == sends_after_park

    # The due wake resumes the SAME occurrence, skips the succeeded send, and
    # finishes inside the one attempt the whole workflow ever had.
    assert await scheduler.run_once(now=BOUNDARY + timedelta(seconds=1)) == 1
    stored = await repo.get_occurrence(OWNER, task.id, "k")
    assert stored.status == "succeeded" and stored.attempt == 1
    assert telegram.sends == sends_after_park
    assert delete.calls == [{"message_id": 501}]


# ── 3. Invalid actions / references / bounds ────────────────────────────────


@pytest.mark.asyncio
async def test_creation_rejects_an_unregistered_action_and_a_bad_reference():
    repo = InMemoryTaskRepository()
    delete = RecordingDeleteTool()
    ctx = ToolContext(telegram=FakeTelegramAPI(), owner_id=OWNER, tz_str="UTC")
    registry = ToolRegistry()
    registry.register(SendMessageTool(ctx))
    registry.register(delete)
    service = TaskCreationService(repo, OWNER, registry)

    with pytest.raises(TaskCreationError):
        await service.create(_payload([_send(), _delete(name="not_a_tool")]), NOW)

    # A forward reference could never resolve.
    with pytest.raises(TaskCreationError):
        await service.create(_payload([_delete(ref_action=2), _send()]), NOW)

    # A field the target tool does not declare as chainable.
    with pytest.raises(TaskCreationError):
        await service.create(_payload([_send(), _delete(field="chat_history")]), NOW)

    # The valid pair is accepted, with the relative wait preserved.
    task = await service.create(_payload([_send(), _delete()]), NOW)
    assert task.actions[0] == _send()
    assert task.actions[1]["not_before_seconds"] == WAIT_SECONDS
    assert task.actions[1]["arguments"]["message_id"] == {
        "$ref": {"action": 1, "field": "message_id"}
    }


def test_action_count_and_wait_bounds_are_enforced():
    base = {
        "label": "bounded",
        "schedule_type": "once",
        "schedule": {"at": "2027-01-01T09:00:00", "timezone": "UTC"},
        "timezone": "UTC",
        "notification_destination": {},
    }
    with pytest.raises(TaskCandidateError):
        TaskCandidate.from_untrusted(
            {**base, "actions": [_send() for _ in range(MAX_ACTIONS + 1)]}
        )

    for seconds in (0, -1, MAX_WAIT_SECONDS + 1, "60", True):
        with pytest.raises(TaskCandidateError):
            TaskCandidate.from_untrusted(
                {**base, "actions": [{**_send(), "not_before_seconds": seconds}]}
            )

    _, _, error = resolve_action_waits(
        [_send(), {**_send(), "not_before": "not-a-time"}],
        timezone_name="UTC",
        reference=NOW,
    )
    assert error

    assert resolve_relative_waits([_send(), _delete()]) == ([None, WAIT_SECONDS], "")
    assert resolve_relative_waits([_send(), _delete(seconds=0)])[1]

    # Both absolute and relative waits on one action is ambiguous.
    _, _, both_error = resolve_action_waits(
        [{**_send(), "not_before": "2027-01-01T00:00:00", "not_before_seconds": 60}],
        timezone_name="UTC",
        reference=NOW,
    )
    assert both_error


def test_payload_size_is_bounded():
    base = {
        "label": "bounded",
        "schedule_type": "once",
        "schedule": {"at": "2027-01-01T09:00:00", "timezone": "UTC"},
        "timezone": "UTC",
        "notification_destination": {},
    }
    with pytest.raises(TaskCandidateError):
        TaskCandidate.from_untrusted(
            {**base, "actions": [{"name": "unknown", "arguments": {"blob": "x" * 40000}}]}
        )


# ── 4. Owner isolation + occurrence uniqueness ─────────────────────────────


@pytest.mark.asyncio
async def test_owner_isolation_and_occurrence_uniqueness_are_preserved():
    repo = InMemoryTaskRepository()
    task = await repo.create_task(OWNER, _payload([_send()]))
    assert await repo.get_task(OTHER_OWNER, task.id) is None

    data = {
        "task_id": task.id,
        "occurrence_key": "same-key",
        "definition_version": task.version,
        "action_snapshot": [_send()],
        "scheduled_for": NOW,
    }
    first = await repo.create_occurrence(OWNER, data)
    second = await repo.create_occurrence(OWNER, data)
    assert first.id == second.id
    occurrences = await repo.list_occurrences(OWNER, task.id)
    assert len([item for item in occurrences if item.occurrence_key == "same-key"]) == 1
    assert await repo.get_occurrence(OTHER_OWNER, task.id, "same-key") is None


# ── 5. Uncertainty: a lost write / timeout never sends twice ───────────────


@pytest.mark.asyncio
async def test_lost_result_write_stops_the_chain_and_never_resends():
    repo = LosingProgressRepository()
    telegram = FakeTelegramAPI(sent_id=501)
    delete = RecordingDeleteTool()
    coordinator, _ = _coordinator(repo, telegram, delete)
    task, claimed = await _start(repo, [_send(), _delete()])
    repo.lose_success_write = True

    result = await coordinator.execute(claimed, now=NOW)

    assert result.status == "failed"
    assert result.error == "action_side_effect_uncertain"
    assert telegram.sends == [(CHAT, TEXT)]
    assert delete.calls == []
    stored = await repo.get_occurrence(OWNER, task.id, "k")
    assert stored.status == "failed"
    assert stored.error_metadata["error_class"] == "action_side_effect_uncertain"
    assert stored.error_metadata["actions"][0]["status"] == "uncertain"
    assert stored.error_metadata["actions"][0]["error"] == "action_result_persist_failed"
    # A terminal occurrence cannot be claimed again: no second send exists.
    assert await repo.claim_occurrence(OWNER, task.id, "k") is None


@pytest.mark.asyncio
async def test_a_send_timeout_is_uncertain_and_never_retried():
    from backend.telegram_api.exceptions import TelegramTimeoutError

    repo = InMemoryTaskRepository()
    telegram = FakeTelegramAPI(error=TelegramTimeoutError("send timed out"))
    delete = RecordingDeleteTool()
    coordinator, _ = _coordinator(repo, telegram, delete)
    task, claimed = await _start(repo, [_send()])

    result = await coordinator.execute(claimed, now=NOW)

    assert result.status == "failed"
    assert result.error == "action_side_effect_uncertain"
    assert telegram.sends == [(CHAT, TEXT)]
    stored = await repo.get_occurrence(OWNER, task.id, "k")
    assert stored.status == "failed"
    assert stored.error_metadata["error_class"] == "action_side_effect_uncertain"
    assert stored.error_metadata["actions"][0]["status"] == "uncertain"
    assert stored.attempt == 1  # no retry consumed
    assert await repo.claim_occurrence(OWNER, task.id, "k") is None


@pytest.mark.asyncio
async def test_an_interrupted_non_idempotent_action_is_not_replayed():
    """A durably 'running' send means the outcome is unknown: fail closed."""

    repo = InMemoryTaskRepository()
    telegram = FakeTelegramAPI(sent_id=501)
    delete = RecordingDeleteTool()
    coordinator, _ = _coordinator(repo, telegram, delete)
    actions = [_send(), _delete()]
    task = await repo.create_task(OWNER, _payload(actions))
    await repo.create_occurrence(OWNER, {
        "task_id": task.id,
        "occurrence_key": "k",
        "definition_version": task.version,
        "action_snapshot": actions,
        "scheduled_for": NOW,
        # A previous attempt died after entering the send (never after a wait).
        "result_metadata": {"actions": [
            {"position": 1, "tool": "send_message", "status": "running"},
            {"position": 2, "tool": "delete_message_by_id", "status": "pending"},
        ]},
    })
    claimed = await repo.claim_occurrence(OWNER, task.id, "k")

    result = await coordinator.execute(claimed, now=NOW)

    assert result.status == "failed"
    assert result.error == "action_side_effect_uncertain"
    assert telegram.sends == []  # never repeated
    assert delete.calls == []


@pytest.mark.asyncio
async def test_uncertainty_keeps_the_frozen_occurrence_status_contract():
    from backend.telegram_api.exceptions import TelegramTimeoutError

    # The DB-facing occurrence status set is unchanged: uncertainty is NOT an
    # occurrence status and can never be written to the row's status column.
    assert "uncertain" not in OCCURRENCE_STATUSES
    assert "action_side_effect_uncertain" not in OCCURRENCE_STATUSES

    repo = InMemoryTaskRepository()
    telegram = FakeTelegramAPI(error=TelegramTimeoutError("send timed out"))
    coordinator, _ = _coordinator(repo, telegram, RecordingDeleteTool())
    task, claimed = await _start(repo, [_send()])
    result = await coordinator.execute(claimed, now=NOW)

    assert result.status in OCCURRENCE_STATUSES
    assert result.status == "failed"
    stored = await repo.get_occurrence(OWNER, task.id, "k")
    assert stored.status == "failed"  # the existing terminal status
    # Uncertainty is the failure REASON plus bounded action-level metadata.
    assert stored.error_metadata["error_class"] == "action_side_effect_uncertain"
    assert stored.error_metadata["actions"][0]["status"] == "uncertain"
    assert "uncertain" in ACTION_RUN_STATUSES


# ── 6. The executor boundary stays the only execution path ─────────────────


def test_task_execution_never_calls_a_tool_directly():
    from pathlib import Path

    source = Path("backend/ai/task_execution.py").read_text(encoding="utf-8")
    # The docstring may NAME the forbidden call; the executable code may not
    # perform it. Every action goes through the single executor boundary.
    assert "await tool.execute(" not in source
    assert "tool.execute(ctx" not in source
    assert "executor.execute_calls(" in source


# ── 7. The deterministic wizard builds exactly this workflow ───────────────


def _draft(**changes):
    base = dict(
        action="message",
        content_mode=STATIC_MODE,
        text=TEXT,
        schedule_type="once",
        once_at="2027-01-01 00:00",
        timezone="UTC",
        delete_after_minutes=2,
    )
    base.update(changes)
    return TaskDraft(**base)


def test_wizard_builds_send_then_delayed_delete():
    candidate = build_candidate(_draft(), chat_id=CHAT, reference=NOW)

    assert candidate["actions"][0] == {"name": "send_message", "arguments": {"text": TEXT}}
    assert candidate["actions"][1] == {
        "name": "delete_message_by_id",
        "arguments": {
            "message_id": {"$ref": {"action": 1, "field": "message_id"}},
            "chat_id": {"$ref": {"action": 1, "field": "chat_id"}},
        },
        "not_before_seconds": 120,
    }
    assert ("After send", "Delete after 2 minutes") in review_lines(
        _draft(), chat_id=CHAT, reference=NOW
    )

    # The wizard's candidate survives the SAME untrusted-candidate boundary the
    # handler persists through: the reserved relative wait is never dropped.
    validated = TaskCandidate.from_untrusted(candidate).as_creation_candidate()
    assert validated["actions"] == candidate["actions"]

    task = SimpleNamespace(
        id=9,
        version=2,
        label=TEXT,
        actions=candidate["actions"],
        ai_instruction=None,
        schedule_type="once",
        schedule=candidate["schedule"],
        timezone="UTC",
        notification_destination={"chat_id": CHAT},
    )
    restored = draft_from_task(task)
    assert restored.post_send == POST_SEND_DELAY
    assert restored.delete_after_minutes == 2
    assert build_candidate(restored, chat_id=CHAT, reference=NOW)["actions"] == candidate["actions"]


def test_editing_an_unrepresentable_chain_is_refused_not_shortened():
    task = SimpleNamespace(
        id=9,
        version=1,
        label="foreign",
        actions=[
            {"name": "send_message", "arguments": {"text": TEXT}},
            {"name": "delete_message_by_id", "arguments": {"message_id": 12345}},
        ],
        ai_instruction=None,
        schedule_type="once",
        schedule={"at": "2027-01-01T00:00:00", "timezone": "UTC"},
        timezone="UTC",
        notification_destination={},
    )
    with pytest.raises(TaskWizardError):
        draft_from_task(task)


def test_delete_after_rejects_out_of_range_values():
    with pytest.raises(TaskWizardError):
        build_candidate(_draft(delete_after_minutes=1441), chat_id=CHAT, reference=NOW)
    with pytest.raises(TaskWizardError):
        build_candidate(_draft(action="bio", delete_after_minutes=5), chat_id=CHAT, reference=NOW)
