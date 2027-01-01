"""Focused write-volume regressions for the Replace interaction registry.

The Replace flow persists one full ``bot_settings`` document per durable
checkpoint. These tests drive the real interaction module against an
in-memory document store and measure exact write counts and serialized
request-body bytes. They never touch Supabase or Telegram.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from telethon.tl import types as tl_types

from backend.ai import chat_interaction, chat_modes, content_language
from backend.bot.handlers import ai_chat_mode
from backend.db import client as db_client
from backend.helper import inline_engine, lifecycle as lifecycle_mod
from backend.helper import panels as panels_mod
from tests import test_chat_interaction_modes as modes


OWNER = modes.OWNER
CHAT = modes.CHAT
MSG = modes.MSG
PROMPT = modes.PROMPT
DOCUMENT_KEY = chat_interaction.DOCUMENT_KEY
MAX_REQUESTS = chat_interaction.MAX_REQUESTS


class _DeleteFailingClient(modes._SelfClient):
    async def delete_messages(self, chat_id, ids):
        self.events.append("delete_original_failed")
        raise RuntimeError("delete refused")


class _DeleteFailingEvent(modes._Event):
    async def delete(self):
        self.deleted += 1
        self.events.append("original_delete_event_failed")
        raise RuntimeError("delete refused")


class _CancellingHelper(modes._HelperClient):
    def __init__(self, events=None):
        super().__init__(events)
        self.cancel_inline_edit = False

    async def edit_message(self, peer, msg_id=None, text=None, buttons=None, **kwargs):
        if self.cancel_inline_edit and isinstance(
            peer,
            (tl_types.InputBotInlineMessageID, tl_types.InputBotInlineMessageID64),
        ):
            self.cancel_inline_edit = False
            raise asyncio.CancelledError()
        return await super().edit_message(
            peer, msg_id=msg_id, text=text, buttons=buttons, **kwargs,
        )


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    store = modes._Store()
    monkeypatch.setattr(db_client, "settings_document_state", store.read)
    monkeypatch.setattr(db_client, "settings_document_write", store.write)
    old_owner = inline_engine.get_owner_id()
    inline_engine.set_owner_id(OWNER)
    chat_modes.reset_for_tests()
    chat_interaction.reset_for_tests()
    content_language.reset_for_tests()
    from backend.telegram_api import auto_delete
    auto_delete.reset_cache_for_tests()
    chat_interaction._last_self_client = None
    monkeypatch.setattr(chat_interaction, "INLINE_ID_WAIT_S", 0.05)
    lifecycle_mod.get_lifecycle().sessions.clear_all()
    panels_mod.get_lifecycle().sessions.clear_all()
    ai_chat_mode.register(None, OWNER)
    modes._install_inline_trigger(monkeypatch)
    try:
        from backend.ai.context.reply_resolver import get_resolver
        get_resolver().clear()
    except Exception:
        pass
    yield store
    inline_engine.set_owner_id(old_owner)
    chat_modes.reset_for_tests()
    chat_interaction.reset_for_tests()
    content_language.reset_for_tests()
    auto_delete.reset_cache_for_tests()
    chat_interaction._last_self_client = None
    lifecycle_mod.get_lifecycle().sessions.clear_all()
    panels_mod.get_lifecycle().sessions.clear_all()


def _history_document(*, count: int = MAX_REQUESTS - 1) -> str:
    requests: dict[str, dict] = {}
    timestamp = "2027-01-01T00:00:00+00:00"
    body = "Historical stored answer " + ("x" * 2300)
    for index in range(count):
        rid = f"{index + 1:010x}"
        requests[rid] = {
            "id": rid,
            "owner_id": OWNER,
            "chat_id": CHAT + 1,
            "message_id": 1000 + index,
            "mode": "edit",
            "prompt": f"Historical prompt {index}",
            "display_prompt": f"Historical prompt {index}",
            "show_question": False,
            "status": "completed",
            "original_deleted": False,
            "helper_chat_id": CHAT + 1,
            "helper_message_ids": [5000 + index],
            "inline_message_id": "",
            "final_message_id": 5000 + index,
            "answer_message_id": 1000 + index,
            "rendered_chunks": [body],
            "response_text": body,
            "companion_text": "",
            "sources": [],
            "capabilities": chat_interaction.optimistic_capabilities(),
            "closed": False,
            "created_at": timestamp,
            "updated_at": timestamp,
        }
    return json.dumps(
        {
            "schema_version": chat_interaction.SCHEMA_VERSION,
            "requests": requests,
            "updated_at": timestamp,
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _fail_write_calls(monkeypatch, store, fail_calls: set[int]) -> dict:
    original = store.write
    state = {"attempts": 0, "failed": []}

    async def write(key: str, value: str) -> bool:
        state["attempts"] += 1
        if state["attempts"] in fail_calls:
            state["failed"].append(state["attempts"])
            store.events.append(f"write_failed:{key}")
            return False
        return await original(key, value)

    monkeypatch.setattr(db_client, "settings_document_write", write)
    return state


def _statuses(store, request_id: str) -> list[str]:
    result = []
    for _key, value in store.writes:
        payload = json.loads(value)
        result.append(payload["requests"][request_id]["status"])
    return result


def _write_bytes(store) -> list[int]:
    return [len(value.encode("utf-8")) for _key, value in store.writes]


async def _begin(monkeypatch, store, *, helper=None, client=None, event=None):
    helper = helper or modes._HelperClient(store.events)
    modes._install_helper(monkeypatch, helper)
    client = client or modes._SelfClient(store.events)
    event = event or modes._Event(events=store.events)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG,
        prompt=PROMPT, display_prompt=PROMPT, show_question=False,
        event=event, client=client,
    )
    return handle, helper, client, event


@pytest.mark.asyncio
async def test_replace_normal_completion_writes_three_documents_and_prunes_history(monkeypatch, _isolated):
    store = _isolated
    seeded = _history_document()
    store.docs[DOCUMENT_KEY] = seeded
    chat_interaction.reset_for_tests()

    handle, helper, client, _event = await _begin(monkeypatch, store)
    assert handle is not None
    assert len(store.writes) == 1
    assert client.deleted == [(CHAT, [MSG])]

    answer = "Final deterministic answer " + ("A" * 1800)
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text=answer,
        result=modes._web_result(answer), event=modes._Event(), client=client,
    )
    assert delivery.success is True
    statuses = _statuses(store, handle.request_id)
    byte_counts = _write_bytes(store)
    total_bytes = sum(byte_counts)
    final_document_bytes = len(store.docs[DOCUMENT_KEY].encode("utf-8"))
    print(
        f"REPLACE_WRITE_VOLUME writes={len(store.writes)} "
        f"statuses={','.join(statuses)} bytes_each={byte_counts} "
        f"total_request_bytes={total_bytes} "
        f"document_bytes={final_document_bytes}"
    )

    assert len(store.writes) == 3
    assert statuses == ["helper_sent", "delivering", "completed"]
    assert all(key == DOCUMENT_KEY for key, _value in store.writes)
    assert total_bytes == sum(byte_counts)
    # The 99 legacy terminal records are pruned by the first write.
    assert all(count < 20_000 for count in byte_counts)
    assert total_bytes < len(seeded.encode("utf-8")) // 5

    record = await chat_interaction.get_request(handle.request_id)
    assert record["status"] == "completed"
    assert record["original_deleted"] is True
    assert answer in record["response_text"]
    assert record["final_message_id"] == handle.helper_message_id
    assert answer in helper.inline_edits[-1]["text"]
    stored_requests = json.loads(store.docs[DOCUMENT_KEY])["requests"]
    assert list(stored_requests) == [handle.request_id]

    chat_interaction.reset_for_tests()
    restored = await chat_interaction.get_request(handle.request_id)
    assert restored["status"] == "completed"
    assert answer in restored["response_text"]
    assert restored["original_deleted"] is True
    assert restored["helper_message_ids"] == [handle.helper_message_id]


@pytest.mark.asyncio
async def test_replace_registration_write_failure_keeps_original_and_cleans_panel(monkeypatch, _isolated):
    store = _isolated
    state = _fail_write_calls(monkeypatch, store, {1})
    handle, _helper, client, _event = await _begin(monkeypatch, store)
    assert handle is None
    assert state["failed"] == [1]
    assert len(client.inline_sent) == 1
    panel_id = client.inline_sent[0]["id"]
    assert client.deleted == [(CHAT, [panel_id])]
    assert (CHAT, [MSG]) not in client.deleted
    assert len(store.writes) == 1
    parsed = json.loads(store.docs[DOCUMENT_KEY])
    record = list(parsed["requests"].values())[0]
    assert record["status"] == "failed"
    assert record["prompt"] == PROMPT


@pytest.mark.asyncio
async def test_replace_handoff_write_failure_keeps_original_and_cleans_panel(monkeypatch, _isolated):
    store = _isolated
    state = _fail_write_calls(monkeypatch, store, {1})
    handle, _helper, client, _event = await _begin(monkeypatch, store)
    assert handle is None
    assert state["failed"] == [1]
    assert len(client.inline_sent) == 1
    panel_id = client.inline_sent[0]["id"]
    assert client.deleted == [(CHAT, [panel_id])]
    assert (CHAT, [MSG]) not in client.deleted
    assert len(store.writes) == 1
    parsed = json.loads(store.docs[DOCUMENT_KEY])
    record = list(parsed["requests"].values())[0]
    assert record["prompt"] == PROMPT
    assert record["status"] == "failed"


@pytest.mark.asyncio
async def test_replace_pre_edit_checkpoint_failure_still_persists_answer(monkeypatch, _isolated):
    store = _isolated
    state = _fail_write_calls(monkeypatch, store, {2})
    handle, helper, client, _event = await _begin(monkeypatch, store)
    assert handle is not None
    answer = "Answer despite checkpoint failure"
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text=answer,
        result=modes._web_result(answer), event=modes._Event(), client=client,
    )
    assert delivery.success is True
    assert state["failed"] == [2]
    assert _statuses(store, handle.request_id) == [
        "helper_sent", "completed",
    ]
    assert answer in helper.inline_edits[-1]["text"]
    record = await chat_interaction.get_request(handle.request_id)
    assert record["status"] == "completed"
    assert answer in record["response_text"]
    assert answer in record["rendered_chunks"][0]
    assert record["original_deleted"] is True


@pytest.mark.asyncio
async def test_replace_completion_write_failure_leaves_recoverable_delivering_state(monkeypatch, _isolated):
    store = _isolated
    state = _fail_write_calls(monkeypatch, store, {3})
    handle, helper, client, _event = await _begin(monkeypatch, store)
    assert handle is not None
    answer = "Answer survives failed completion write"
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text=answer,
        result=modes._web_result(answer), event=modes._Event(), client=client,
    )
    assert delivery.success is True
    assert state["failed"] == [3]
    assert _statuses(store, handle.request_id) == [
        "helper_sent", "delivering",
    ]
    chat_interaction.reset_for_tests()
    restored = await chat_interaction.get_request(handle.request_id)
    assert restored["status"] == "delivering"
    assert answer in restored["response_text"]
    assert restored["original_deleted"] is True
    assert restored["final_message_id"] == 0
    panel_id = handle.helper_message_id
    assert await chat_interaction.edit_reply_view(
        handle.request_id, CHAT, panel_id, "answer",
    ) is True
    assert answer in helper.inline_edits[-1]["text"]


@pytest.mark.asyncio
async def test_replace_final_panel_edit_failure_persists_failed_answer(monkeypatch, _isolated):
    store = _isolated
    handle, helper, client, _event = await _begin(monkeypatch, store)
    assert handle is not None
    helper.fail_inline_edit = True
    answer = "Answer kept after final edit failure"
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text=answer,
        result=modes._web_result(answer), event=modes._Event(), client=client,
    )
    assert delivery.success is False
    assert _statuses(store, handle.request_id) == [
        "helper_sent", "delivering", "failed",
    ]
    record = await chat_interaction.get_request(handle.request_id)
    assert record["status"] == "failed"
    assert answer in record["response_text"]
    assert record["final_message_id"] == 0
    assert record["answer_message_id"] == 0
    assert record["original_deleted"] is True
    assert record["helper_message_ids"] == [handle.helper_message_id]


@pytest.mark.asyncio
async def test_replace_original_delete_failure_is_persisted_at_completion(monkeypatch, _isolated):
    store = _isolated
    handle, _helper, client, event = await _begin(
        monkeypatch, store,
        client=_DeleteFailingClient(store.events),
        event=_DeleteFailingEvent(events=store.events),
    )
    assert handle is not None
    assert handle.original_deleted is False
    assert client.inline_sent
    assert client.deleted == []
    assert event.deleted == 1
    answer = "Answer with original retained"
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text=answer,
        result=modes._web_result(answer), event=event, client=client,
    )
    assert delivery.success is True
    assert len(store.writes) == 3
    record = await chat_interaction.get_request(handle.request_id)
    assert record["status"] == "completed"
    assert record["original_deleted"] is False
    assert answer in record["response_text"]


@pytest.mark.asyncio
async def test_replace_interrupted_final_edit_recovers_delivering_answer(monkeypatch, _isolated):
    store = _isolated
    helper = _CancellingHelper(store.events)
    handle, helper, client, _event = await _begin(
        monkeypatch, store, helper=helper,
    )
    assert handle is not None
    answer = "Answer survives interrupted final edit"
    helper.cancel_inline_edit = True
    with pytest.raises(asyncio.CancelledError):
        await handle.deliver_success(
            user_message=PROMPT, response_text=answer,
            result=modes._web_result(answer), event=modes._Event(), client=client,
        )
    assert _statuses(store, handle.request_id) == [
        "helper_sent", "delivering",
    ]
    chat_interaction.reset_for_tests()
    restored = await chat_interaction.get_request(handle.request_id)
    assert restored["status"] == "delivering"
    assert answer in restored["response_text"]
    assert restored["original_deleted"] is True
    panel_id = handle.helper_message_id
    assert await chat_interaction.edit_reply_view(
        handle.request_id, CHAT, panel_id, "answer",
    ) is True
    assert answer in helper.inline_edits[-1]["text"]


@pytest.mark.asyncio
async def test_replace_crash_after_handoff_and_delete_keeps_panel_controllable(monkeypatch, _isolated):
    store = _isolated
    handle, _helper, client, _event = await _begin(monkeypatch, store)
    assert handle is not None
    assert len(store.writes) == 1
    assert client.deleted == [(CHAT, [MSG])]
    panel_id = handle.helper_message_id
    chat_interaction.reset_for_tests()
    chat_interaction._last_self_client = client
    restored = await chat_interaction.get_request(handle.request_id)
    assert restored["status"] == "helper_sent"
    assert restored["prompt"] == PROMPT
    assert restored["helper_message_ids"] == [panel_id]
    assert restored["inline_message_id"]
    ok, detail = await chat_interaction.close_reply_request(
        handle.request_id, CHAT, panel_id,
    )
    assert ok is True and detail == "Dismissed."
    assert (CHAT, [panel_id]) in client.deleted
    closed = await chat_interaction.get_request(handle.request_id)
    assert closed["closed"] is True
    assert closed["status"] == "closed"


@pytest.mark.asyncio
async def test_replace_finish_silent_uses_one_post_handoff_write(monkeypatch, _isolated):
    store = _isolated
    handle, _helper, client, _event = await _begin(monkeypatch, store)
    assert handle is not None
    assert len(store.writes) == 1
    await handle.finish_silent()
    assert len(store.writes) == 2
    record = await chat_interaction.get_request(handle.request_id)
    assert record["status"] == "completed"
    assert record["closed"] is True
    assert record["original_deleted"] is True
    assert client.deleted == [(CHAT, [MSG]), (CHAT, [handle.helper_message_id])]


@pytest.mark.asyncio
async def test_duplicate_dismiss_is_idempotent_and_does_not_rewrite_document(monkeypatch, _isolated):
    store = _isolated
    handle, _helper, client, _event = await _begin(monkeypatch, store)
    assert handle is not None
    answer = "Completed answer"
    delivery = await handle.deliver_success(
        user_message=PROMPT, response_text=answer,
        result=modes._web_result(answer), event=modes._Event(), client=client,
    )
    assert delivery.success is True
    assert len(store.writes) == 3
    panel_id = handle.helper_message_id
    first = await chat_interaction.close_reply_request(
        handle.request_id, CHAT, panel_id,
    )
    assert first == (True, "Dismissed.")
    writes_after_close = len(store.writes)
    deletes_after_close = list(client.deleted)
    second = await chat_interaction.close_reply_request(
        handle.request_id, CHAT, panel_id,
    )
    assert second == (True, "Already dismissed.")
    assert len(store.writes) == writes_after_close
    assert client.deleted == deletes_after_close
    assert writes_after_close == 4


@pytest.mark.asyncio
async def test_concurrent_state_changes_during_final_edit_are_preserved(monkeypatch, _isolated):
    store = _isolated
    handle, helper, client, _event = await _begin(monkeypatch, store)
    assert handle is not None
    panel_id = handle.helper_message_id
    started = asyncio.Event()
    release = asyncio.Event()
    original_edit = helper.edit_message

    async def paused_edit(peer, msg_id=None, text=None, buttons=None, **kwargs):
        if isinstance(
            peer,
            (tl_types.InputBotInlineMessageID, tl_types.InputBotInlineMessageID64),
        ):
            started.set()
            await release.wait()
        return await original_edit(
            peer, msg_id=msg_id, text=text, buttons=buttons, **kwargs,
        )

    helper.edit_message = paused_edit
    answer = "Concurrent completion answer"
    task = asyncio.create_task(handle.deliver_success(
        user_message=PROMPT, response_text=answer,
        result=modes._web_result(answer), event=modes._Event(), client=client,
    ))
    try:
        await asyncio.wait_for(started.wait(), timeout=2.0)
        assert (await chat_interaction.get_request(handle.request_id))["status"] == "delivering"
        assert await chat_interaction.update_request(
            handle.request_id, show_question=True,
        ) is True
        other, error = await chat_interaction.register_request(
            owner_id=OWNER, chat_id=CHAT, message_id=MSG + 1, mode="replace",
            prompt="Concurrent second request", display_prompt="Concurrent second request",
            show_question=False,
        )
        assert error == "" and other is not None
    finally:
        release.set()
    delivery = await asyncio.wait_for(task, timeout=2.0)
    assert delivery.success is True
    assert len(store.writes) == 5
    final = await chat_interaction.get_request(handle.request_id)
    assert final["status"] == "completed"
    assert answer in final["response_text"]
    assert final["show_question"] is True
    assert final["original_deleted"] is True
    assert final["final_message_id"] == panel_id
    second = await chat_interaction.get_request(other["id"])
    assert second is not None
    assert second["prompt"] == "Concurrent second request"
    assert store.docs[DOCUMENT_KEY] == store.writes[-1][1]
