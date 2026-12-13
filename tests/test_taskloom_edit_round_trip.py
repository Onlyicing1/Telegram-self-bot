"""Message post-send behavior can be changed when EDITING an existing task.

The three behaviors (Keep / Delete Instantly / Delete After Delay) are the
same mutable setting in creation and editing: this file drives the real
wizard handler through create -> edit -> save -> reopen for all three, and
checks that the stored definition keeps the exact ``$ref`` targeting and the
durable RELATIVE wait.
"""
from __future__ import annotations

import asyncio

import pytest

from backend.ai.database.task_repository import InMemoryTaskRepository
from backend.ai.task_contract import WAIT_SECONDS_KEY
from backend.ai.task_wizard import (
    INSTANT_DELETE_SECONDS,
    POST_SEND_DELAY,
    POST_SEND_INSTANT,
    POST_SEND_KEEP,
    STEP_DETAILS,
    TaskDraft,
    draft_from_task,
)

OWNER = 7310
CHAT = -1004


def _fixture(monkeypatch):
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
    return handler, repo


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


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


def _pairs(buttons):
    pairs = []
    for row in buttons or []:
        for button in (row if isinstance(row, list) else [row]):
            raw = getattr(button, "data", button)
            data = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
            pairs.append((str(getattr(button, "text", "")), data))
    return pairs


def _stored_task(repo):
    tasks = _run(repo.list_tasks(OWNER))
    assert len(tasks) == 1
    return tasks[0]


def _delete_action(task):
    assert len(task.actions) == 2
    action = task.actions[1]
    assert action["name"] == "delete_message_by_id"
    return action


def test_create_then_edit_switches_all_three_behaviors(monkeypatch):
    handler, repo = _fixture(monkeypatch)
    try:
        # CREATE with a custom delay.
        handler._store(_message_draft(post_send=POST_SEND_DELAY, delete_after_minutes=5))
        _run(handler._wizard_create(handler._draft(OWNER), CHAT))
        task = _stored_task(repo)
        action = _delete_action(task)
        assert action["arguments"]["message_id"] == {"$ref": {"action": 1, "field": "message_id"}}
        assert action["arguments"]["chat_id"] == {"$ref": {"action": 1, "field": "chat_id"}}
        assert action[WAIT_SECONDS_KEY] == 300
        assert "not_before" not in action  # RELATIVE wait, never absolute

        # EDIT: reopen shows the saved delay, then switch to instant.
        _title, body, _buttons = _run(handler._wizard_panel(None, f"edit:{task.id}"))
        assert "Delete after 5 minutes" in body
        assert handler._draft(OWNER).post_send == POST_SEND_DELAY
        _run(handler._wizard_action(None, f"step:{handler.STEP_DETAILS}", CHAT))
        _run(handler._wizard_action(None, "set:post_send:instant", CHAT))
        _run(handler._wizard_create(handler._draft(OWNER), CHAT))
        task = _stored_task(repo)
        assert _delete_action(task)[WAIT_SECONDS_KEY] == INSTANT_DELETE_SECONDS
        assert draft_from_task(task).post_send == POST_SEND_INSTANT

        # EDIT again: change the custom delay of the delayed behavior.
        handler._drafts.clear()
        _run(handler._wizard_panel(None, f"edit:{task.id}"))
        _run(handler._wizard_action(None, "set:post_send:delay", CHAT))
        _run(handler._wizard_input_handler("delete_after")("12", 1, 2, 0, 0))
        assert handler._draft(OWNER).delete_after_minutes == 12
        _run(handler._wizard_create(handler._draft(OWNER), CHAT))
        task = _stored_task(repo)
        assert _delete_action(task)[WAIT_SECONDS_KEY] == 720
        assert draft_from_task(task).delete_after_minutes == 12

        # EDIT to Keep Message: the delete action really disappears.
        handler._drafts.clear()
        _run(handler._wizard_panel(None, f"edit:{task.id}"))
        _run(handler._wizard_action(None, "set:post_send:keep", CHAT))
        _run(handler._wizard_create(handler._draft(OWNER), CHAT))
        task = _stored_task(repo)
        assert len(task.actions) == 1
        assert task.actions[0]["name"] == "send_message"
        assert draft_from_task(task).post_send == POST_SEND_KEEP
        assert draft_from_task(task).delete_after_minutes == 0

        # Reopening after the edit shows the newest persisted value.
        handler._drafts.clear()
        _title, body, _buttons = _run(handler._wizard_panel(None, f"edit:{task.id}"))
        assert "Keep Message" in body

        # And switching back to a delay builds the durable chain again.
        _run(handler._wizard_action(None, "set:post_send:delay", CHAT))
        _run(handler._wizard_input_handler("delete_after")("2", 1, 2, 0, 0))
        _run(handler._wizard_create(handler._draft(OWNER), CHAT))
        task = _stored_task(repo)
        assert _delete_action(task)[WAIT_SECONDS_KEY] == 120
    finally:
        handler._drafts.clear()


def test_edit_hub_exposes_the_after_send_control(monkeypatch):
    handler, repo = _fixture(monkeypatch)
    try:
        handler._store(_message_draft(post_send=POST_SEND_INSTANT))
        _run(handler._wizard_create(handler._draft(OWNER), CHAT))
        task = _stored_task(repo)

        handler._drafts.clear()
        _title, body, buttons = _run(handler._wizard_panel(None, f"edit:{task.id}"))
        labels = [label for label, _data in _pairs(buttons)]
        assert "**After send:** Delete after 2 seconds" in body
        assert any("After-send behavior" in label for label in labels)

        # Its own row lands on the page that owns the three choices.
        data = dict((label, data) for label, data in _pairs(buttons))
        row = next(d for label, d in data.items() if "After-send behavior" in label)
        assert row == f"action:taskloom_wizard:step:{STEP_DETAILS}"
        _run(handler._wizard_action(None, f"step:{STEP_DETAILS}", CHAT))
        _title, body, buttons = handler._wizard_render(handler._draft(OWNER))
        labels = [label for label, _data in _pairs(buttons)]
        for label in ("Keep Message", "Delete Instantly", "Delete After Delay"):
            assert label in labels
    finally:
        handler._drafts.clear()
