"""Regression tests for the approved interaction-request retention policy.

Active requests are always kept and recoverable across restart. Closed records
are deleted from storage immediately, only the latest completed interaction is
kept for its visible response controls, and at most ten bounded failure
summaries are retained. These tests use the real interaction module against an
in-memory document store; they never touch Supabase or Telegram.
"""
from __future__ import annotations

import asyncio
import copy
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


class _CancelInlineHelper(modes._HelperClient):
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


def _persisted(store) -> dict:
    raw = store.docs.get(DOCUMENT_KEY)
    if not raw:
        return {}
    return json.loads(raw)["requests"]


def _document_bytes(store) -> int:
    raw = store.docs.get(DOCUMENT_KEY)
    return len(raw.encode("utf-8")) if raw else 0


def _write_bytes(store) -> list[int]:
    return [len(value.encode("utf-8")) for _key, value in store.writes]


def _stored_answer(record: dict) -> str:
    return str(
        record.get("response_text")
        or "".join(record.get("rendered_chunks") or [])
    )


async def _begin(
    monkeypatch, store, *, helper=None, client=None, event=None,
    message_id=MSG, prompt=PROMPT,
):
    helper = helper or modes._HelperClient(store.events)
    modes._install_helper(monkeypatch, helper)
    client = client or modes._SelfClient(store.events)
    event = event or modes._Event(message_id=message_id, events=store.events)
    handle = await chat_interaction.begin_replace_request(
        owner_id=OWNER, chat_id=CHAT, message_id=message_id,
        prompt=prompt, display_prompt=prompt, show_question=False,
        event=event, client=client,
    )
    return handle, helper, client, event


async def _complete(handle, helper, client, *, prompt=PROMPT, answer="Final answer"):
    return await handle.deliver_success(
        user_message=prompt, response_text=answer,
        result=modes._web_result(answer), event=modes._Event(), client=client,
    )


async def _failed_request(
    *, message_id: int, prompt: str = "Failed prompt", answer: str = "Failure answer",
    response_text: str | None = None, sources=None,
):
    record, error = await chat_interaction.register_request(
        owner_id=OWNER, chat_id=CHAT, message_id=message_id, mode="edit",
        prompt=prompt, display_prompt=prompt, show_question=False,
        capabilities=chat_interaction.optimistic_capabilities(),
    )
    assert error == "" and record is not None
    fields = {
        "status": "failed",
        "response_text": response_text if response_text is not None else answer,
        "rendered_chunks": [
            response_text if response_text is not None else answer,
        ],
        "sources": sources or [],
    }
    assert await chat_interaction.update_request(record["id"], **fields) is True
    return record["id"]


@pytest.mark.asyncio
async def test_active_requests_survive_cleanup_and_restart_recovery(
    monkeypatch, _isolated,
):
    store = _isolated
    helper = modes._HelperClient(store.events)
    client = modes._SelfClient(store.events)
    modes._install_helper(monkeypatch, helper)

    for index in range(12):
        await _failed_request(message_id=MSG + 100 + index, prompt=f"old failure {index}")

    old_handle, _helper, _client, _event = await _begin(
        monkeypatch, store, helper=helper, client=client,
        message_id=MSG + 1, prompt="old completed prompt",
    )
    assert old_handle is not None
    assert (await _complete(
        old_handle, helper, client, prompt="old completed prompt", answer="old answer",
    )).success is True

    active_handle, _helper, _client, _event = await _begin(
        monkeypatch, store, helper=helper, client=client,
        message_id=MSG + 2, prompt="active prompt",
    )
    assert active_handle is not None
    active_answer = "Interrupted answer survives restart"
    assert await chat_interaction.update_request(
        active_handle.request_id,
        status="delivering",
        response_text=active_answer,
        rendered_chunks=[active_answer],
        sources=[{"title": "Active source", "url": "https://example.com/active"}],
        capabilities=chat_interaction.optimistic_capabilities(),
        answer_message_id=active_handle.helper_message_id,
    ) is True

    for index in range(12):
        await _failed_request(
            message_id=MSG + 200 + index, prompt=f"new failure {index}",
        )

    persisted = _persisted(store)
    assert active_handle.request_id in persisted
    active = persisted[active_handle.request_id]
    assert active["status"] == "delivering"
    assert active["prompt"] == "active prompt"
    assert active_answer in (
        active.get("response_text") or "".join(active.get("rendered_chunks") or [])
    )
    assert active["helper_message_ids"] == [active_handle.helper_message_id]
    failures = [r for r in persisted.values() if r.get("status") == "failed"]
    assert len(failures) == chat_interaction.MAX_FAILURE_SUMMARIES

    chat_interaction.reset_for_tests()
    restored = await chat_interaction.get_request(active_handle.request_id)
    assert restored is not None
    assert restored["status"] == "delivering"
    assert restored["prompt"] == "active prompt"
    assert restored["response_text"] == active_answer
    assert restored["helper_message_ids"] == [active_handle.helper_message_id]
    assert restored["inline_message_id"]
    assert await chat_interaction.edit_reply_view(
        active_handle.request_id, CHAT, active_handle.helper_message_id, "answer",
    ) is True
    assert active_answer in helper.inline_edits[-1]["text"]


@pytest.mark.asyncio
async def test_completed_and_closed_history_is_removed_according_to_policy(
    monkeypatch, _isolated,
):
    store = _isolated
    helper = modes._HelperClient(store.events)
    client = modes._SelfClient(store.events)
    modes._install_helper(monkeypatch, helper)

    first, _helper, _client, _event = await _begin(
        monkeypatch, store, helper=helper, client=client,
        message_id=MSG + 1, prompt="first prompt",
    )
    assert first is not None
    assert (await _complete(
        first, helper, client, prompt="first prompt", answer="first answer",
    )).success is True
    assert list(_persisted(store)) == [first.request_id]

    second, _helper, _client, _event = await _begin(
        monkeypatch, store, helper=helper, client=client,
        message_id=MSG + 2, prompt="second prompt",
    )
    assert second is not None
    assert (await _complete(
        second, helper, client, prompt="second prompt", answer="second answer",
    )).success is True
    persisted = _persisted(store)
    assert list(persisted) == [second.request_id]
    assert await chat_interaction.get_request(first.request_id) is None

    ok, detail = await chat_interaction.close_reply_request(
        second.request_id, CHAT, second.helper_message_id,
    )
    assert ok is True and detail == "Dismissed."
    assert _persisted(store) == {}
    assert await chat_interaction.get_request(second.request_id) is not None
    duplicate = await chat_interaction.close_reply_request(
        second.request_id, CHAT, second.helper_message_id,
    )
    assert duplicate == (True, "Already dismissed.")
    assert _persisted(store) == {}


@pytest.mark.asyncio
async def test_no_more_than_ten_recent_failure_summaries_are_retained(_isolated):
    store = _isolated
    ids = []
    for index in range(12):
        rid = await _failed_request(
            message_id=MSG + index, prompt=f"failure prompt {index}",
            answer=f"failure answer {index}",
        )
        ids.append(rid)
        persisted = _persisted(store)
        assert len(persisted) <= chat_interaction.MAX_FAILURE_SUMMARIES
    persisted = _persisted(store)
    assert len(persisted) == chat_interaction.MAX_FAILURE_SUMMARIES
    assert set(persisted) == set(ids[-chat_interaction.MAX_FAILURE_SUMMARIES:])
    for old_id in ids[:-chat_interaction.MAX_FAILURE_SUMMARIES]:
        assert await chat_interaction.get_request(old_id) is None
    newest = await chat_interaction.get_request(ids[-1])
    assert newest is not None and newest["status"] == "failed"


@pytest.mark.asyncio
async def test_failure_summaries_remain_bounded_in_size(_isolated):
    store = _isolated
    huge_prompt = "P" * 20000
    huge_answer = "A" * 50000
    huge_sources = [
        {
            "title": f"Title {index} " + ("T" * 300),
            "url": f"https://example.com/{index}/" + ("u" * 1800),
        }
        for index in range(16)
    ]
    rid = await _failed_request(
        message_id=MSG, prompt=huge_prompt, response_text=huge_answer,
        sources=huge_sources,
    )
    persisted = _persisted(store)
    raw = persisted[rid]
    raw_bytes = len(
        json.dumps(raw, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    assert raw_bytes <= chat_interaction.MAX_FAILURE_SUMMARY_BYTES
    assert len(raw.get("prompt", "")) <= chat_interaction.FAILURE_PROMPT_LIMIT
    assert len(raw.get("response_text", "")) <= chat_interaction.FAILURE_RESPONSE_LIMIT
    assert len(raw.get("sources", [])) <= chat_interaction.FAILURE_MAX_SOURCES

    restored = await chat_interaction.get_request(rid)
    assert restored is not None
    restored_bytes = len(
        json.dumps(restored, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    assert restored_bytes <= chat_interaction.MAX_FAILURE_SUMMARY_BYTES
    assert len(restored["prompt"]) <= chat_interaction.FAILURE_PROMPT_LIMIT
    assert len(restored["response_text"]) <= chat_interaction.FAILURE_RESPONSE_LIMIT
    assert len(restored["sources"]) <= chat_interaction.FAILURE_MAX_SOURCES

    for index in range(9):
        await _failed_request(
            message_id=MSG + 1 + index, prompt=f"bounded failure {index}",
            answer="short failure answer",
        )
    assert len(_persisted(store)) == chat_interaction.MAX_FAILURE_SUMMARIES
    assert _document_bytes(store) <= (
        chat_interaction.MAX_FAILURE_SUMMARIES
        * chat_interaction.MAX_FAILURE_SUMMARY_BYTES
        + 1024
    )


@pytest.mark.asyncio
async def test_concurrent_updates_preserve_unrelated_active_requests(_isolated):
    store = _isolated
    first, error = await chat_interaction.register_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG, mode="edit",
        prompt="first active", display_prompt="first active", show_question=False,
    )
    second, error2 = await chat_interaction.register_request(
        owner_id=OWNER, chat_id=CHAT, message_id=MSG + 1, mode="replace",
        prompt="second active", display_prompt="second active", show_question=False,
    )
    assert error == error2 == "" and first is not None and second is not None

    async def update_first():
        return await chat_interaction.update_request(
            first["id"], status="delivering",
            response_text="first answer", rendered_chunks=["first answer"],
            helper_message_ids=[7001],
        )

    async def update_second():
        return await chat_interaction.update_request(
            second["id"], status="helper_sent",
            helper_chat_id=CHAT, helper_message_ids=[7002],
            inline_message_id="",
        )

    async def register_third():
        return await chat_interaction.register_request(
            owner_id=OWNER, chat_id=CHAT, message_id=MSG + 2, mode="edit",
            prompt="third active", display_prompt="third active",
            show_question=False,
        )

    results = await asyncio.gather(
        update_first(), update_second(), register_third(),
    )
    assert results[0] is True and results[1] is True
    third, third_error = results[2]
    assert third_error == "" and third is not None
    persisted = _persisted(store)
    assert {first["id"], second["id"], third["id"]} <= set(persisted)
    assert _stored_answer(persisted[first["id"]]) == "first answer"
    assert persisted[first["id"]]["status"] == "delivering"
    assert persisted[second["id"]]["helper_message_ids"] == [7002]
    assert persisted[third["id"]]["prompt"] == "third active"

    # A concurrent failure update must not drop the other active request.
    results = await asyncio.gather(
        chat_interaction.update_request(
            third["id"], status="failed", response_text="third failed",
        ),
        chat_interaction.update_request(
            first["id"], status="delivering", response_text="first updated",
            rendered_chunks=["first updated"],
        ),
    )
    assert results == [True, True]
    persisted = _persisted(store)
    assert _stored_answer(persisted[first["id"]]) == "first updated"
    assert persisted[first["id"]]["status"] == "delivering"
    assert persisted[second["id"]]["status"] == "helper_sent"
    assert persisted[third["id"]]["status"] == "failed"


@pytest.mark.asyncio
async def test_retry_and_interrupted_transition_recovery(monkeypatch, _isolated):
    store = _isolated
    helper = modes._HelperClient(store.events)
    client = modes._SelfClient(store.events)
    modes._install_helper(monkeypatch, helper)

    original_write = store.write
    calls = {"count": 0}

    async def flaky_write(key: str, value: str) -> bool:
        calls["count"] += 1
        if calls["count"] == 3:
            return False
        return await original_write(key, value)

    monkeypatch.setattr(db_client, "settings_document_write", flaky_write)
    handle, _helper, _client, _event = await _begin(
        monkeypatch, store, helper=helper, client=client,
        message_id=MSG + 1, prompt="retry prompt",
    )
    assert handle is not None
    answer = "Answer kept for retry"
    delivery = await _complete(
        handle, helper, client, prompt="retry prompt", answer=answer,
    )
    assert delivery.success is True
    persisted = _persisted(store)
    assert persisted[handle.request_id]["status"] == "delivering"
    assert answer in _stored_answer(persisted[handle.request_id])
    assert persisted[handle.request_id]["original_deleted"] is True

    # A retry of the completion transition persists the terminal state.
    assert await chat_interaction.update_request(
        handle.request_id, status="completed",
    ) is True
    persisted = _persisted(store)
    assert persisted[handle.request_id]["status"] == "completed"
    chat_interaction.reset_for_tests()
    restored = await chat_interaction.get_request(handle.request_id)
    assert restored is not None and restored["status"] == "completed"
    assert answer in restored["response_text"]

    # A cancelled final panel edit also leaves the durable delivering answer.
    cancelling = _CancelInlineHelper(store.events)
    modes._install_helper(monkeypatch, cancelling)
    monkeypatch.setattr(db_client, "settings_document_write", store.write)
    second, _helper, _client, _event = await _begin(
        monkeypatch, store, helper=cancelling, client=client,
        message_id=MSG + 2, prompt="cancelled prompt",
    )
    assert second is not None
    cancelling.cancel_inline_edit = True
    with pytest.raises(asyncio.CancelledError):
        await _complete(
            second, cancelling, client, prompt="cancelled prompt",
            answer="Cancelled answer kept",
        )
    persisted = _persisted(store)
    assert persisted[second.request_id]["status"] == "delivering"
    assert "Cancelled answer kept" in _stored_answer(persisted[second.request_id])
    chat_interaction.reset_for_tests()
    restored = await chat_interaction.get_request(second.request_id)
    assert restored is not None and restored["status"] == "delivering"
    assert await chat_interaction.edit_reply_view(
        second.request_id, CHAT, second.helper_message_id, "answer",
    ) is True
    assert "Cancelled answer kept" in cancelling.inline_edits[-1]["text"]


@pytest.mark.asyncio
async def test_repeated_lifecycle_transitions_do_not_recreate_unbounded_history(
    monkeypatch, _isolated,
):
    store = _isolated
    helper = modes._HelperClient(store.events)
    client = modes._SelfClient(store.events)
    modes._install_helper(monkeypatch, helper)
    last_handle = None
    for index in range(15):
        handle, _helper, _client, _event = await _begin(
            monkeypatch, store, helper=helper, client=client,
            message_id=MSG + 100 + index, prompt=f"repeated prompt {index}",
        )
        assert handle is not None
        last_handle = handle
        assert (await _complete(
            handle, helper, client, prompt=f"repeated prompt {index}",
            answer=f"repeated answer {index}",
        )).success is True
        persisted = _persisted(store)
        assert len(persisted) <= chat_interaction.MAX_RETAINED_COMPLETED
        assert all(
            record.get("status") == "completed" and not record.get("closed")
            for record in persisted.values()
        )
        assert _document_bytes(store) < 20_000
    assert last_handle is not None
    ok, detail = await chat_interaction.close_reply_request(
        last_handle.request_id, CHAT, last_handle.helper_message_id,
    )
    assert ok is True and detail == "Dismissed."
    assert _persisted(store) == {}
    assert _document_bytes(store) < 1024


@pytest.mark.asyncio
async def test_existing_request_functionality_remains_unchanged(
    monkeypatch, _isolated,
):
    store = _isolated
    history = _legacy_history_records(40)
    store.docs[DOCUMENT_KEY] = json.dumps(
        {
            "schema_version": chat_interaction.SCHEMA_VERSION,
            "requests": history,
            "updated_at": "2026-12-31T00:00:00+00:00",
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    chat_interaction.reset_for_tests()
    helper = modes._HelperClient(store.events)
    client = modes._SelfClient(store.events)
    modes._install_helper(monkeypatch, helper)
    handle, _helper, _client, _event = await _begin(
        monkeypatch, store, helper=helper, client=client,
        message_id=MSG + 5, prompt="Visible prompt",
    )
    assert handle is not None
    answer = "Visible answer with sources"
    delivery = await _complete(
        handle, helper, client, prompt="Visible prompt", answer=answer,
    )
    assert delivery.success is True
    assert client.inline_sent[-1]["id"] == handle.helper_message_id
    assert answer in helper.inline_edits[-1]["text"]
    labels = modes._button_texts(client.inline_sent[-1]["buttons"])
    assert any("Sources" in label for label in labels)
    assert any("Continue Search" in label for label in labels)
    assert any("Answer Is Wrong" in label for label in labels)
    assert any("Chat mode" in label for label in labels)
    assert any("Dismiss" in label for label in labels)

    assert await chat_interaction.edit_reply_view(
        handle.request_id, CHAT, handle.helper_message_id, "sources",
    ) is True
    assert "Stored source records: 3" in helper.inline_edits[-1]["text"]

    engine = modes._FollowupEngine([modes._web_result("Expanded visible answer")])
    modes._install_followup_engine(monkeypatch, engine)
    callback = modes._Event(chat_id=CHAT, message_id=handle.helper_message_id)
    callback.message_id = handle.helper_message_id
    assert await chat_interaction.continue_reply_search(
        handle.request_id, CHAT, handle.helper_message_id,
        event=callback, engine=engine,
    ) is True
    assert engine.calls == 1
    assert "Expanded visible answer" in helper.inline_edits[-1]["text"]
    assert helper.inline_edits[-1]["message_id"] == handle.helper_message_id
    updated = await chat_interaction.get_request(handle.request_id)
    assert updated is not None and updated["status"] == "completed"
    assert "Expanded visible answer" in updated["response_text"]

    ok, detail = await chat_interaction.close_reply_request(
        handle.request_id, CHAT, handle.helper_message_id,
    )
    assert ok is True and detail == "Dismissed."
    assert _persisted(store) == {}
    assert await chat_interaction.close_reply_request(
        handle.request_id, CHAT, handle.helper_message_id,
    ) == (True, "Already dismissed.")


def _legacy_history_records(count: int, answer_len: int = 2300) -> dict:
    requests: dict[str, dict] = {}
    timestamp = "2026-12-31T00:00:00+00:00"
    for index in range(count):
        rid = f"{index + 1:010x}"
        body = "Historical stored answer " + ("x" * answer_len)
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
    return requests


def _legacy_prune(requests: dict) -> dict:
    if len(requests) <= chat_interaction.MAX_REQUESTS:
        return dict(requests)
    active = {
        rid: rec for rid, rec in requests.items()
        if rec.get("status") not in ("completed", "failed", "closed")
    }
    terminal = [
        (rid, rec) for rid, rec in requests.items() if rid not in active
    ]
    terminal.sort(key=lambda item: item[1].get("created_at") or "", reverse=True)
    keep = max(0, int(chat_interaction.MAX_REQUESTS) - len(active))
    kept = dict(active)
    for rid, rec in terminal[:keep]:
        kept[rid] = rec
    return kept


def _legacy_render(requests: dict) -> str:
    kept = _legacy_prune(requests)
    return json.dumps(
        {
            "schema_version": chat_interaction.SCHEMA_VERSION,
            "requests": {
                rid: chat_interaction._storage_record(rec)
                for rid, rec in kept.items()
            },
            "updated_at": "2027-01-01T00:00:00+00:00",
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _registered_snapshot(helper_sent: dict) -> dict:
    record = copy.deepcopy(helper_sent)
    record["status"] = "registered"
    record["helper_chat_id"] = 0
    record["helper_message_ids"] = []
    record["inline_message_id"] = ""
    record["original_deleted"] = False
    record.pop("final_message_id", None)
    record.pop("answer_message_id", None)
    return record


@pytest.mark.asyncio
async def test_write_count_and_serialized_payload_volume_are_reduced(
    monkeypatch, _isolated,
):
    store = _isolated
    history = _legacy_history_records(chat_interaction.MAX_REQUESTS - 1)
    store.docs[DOCUMENT_KEY] = _legacy_render(history)
    chat_interaction.reset_for_tests()
    helper = modes._HelperClient(store.events)
    client = modes._SelfClient(store.events)
    modes._install_helper(monkeypatch, helper)
    handle, _helper, _client, _event = await _begin(
        monkeypatch, store, helper=helper, client=client,
        message_id=MSG, prompt=PROMPT,
    )
    assert handle is not None
    answer = "Final deterministic answer " + ("A" * 1800)
    delivery = await _complete(
        handle, helper, client, prompt=PROMPT, answer=answer,
    )
    assert delivery.success is True

    new_writes = len(store.writes)
    new_bytes = sum(_write_bytes(store))
    states: dict[str, dict] = {}
    for _key, value in store.writes:
        record = json.loads(value)["requests"][handle.request_id]
        states[record["status"]] = record
    old_writes = 4
    old_sizes = []
    for state in (
        _registered_snapshot(states["helper_sent"]),
        states["helper_sent"],
        states["delivering"],
        states["completed"],
    ):
        legacy_requests = dict(history)
        legacy_requests[handle.request_id] = state
        old_sizes.append(len(_legacy_render(legacy_requests).encode("utf-8")))
    old_bytes = sum(old_sizes)
    assert new_writes == 3 and old_writes == 4
    assert new_bytes < old_bytes // 10
    print(
        "RETENTION_POLICY_MEASUREMENT "
        f"history_records={len(history)} "
        f"old_writes={old_writes} old_bytes={old_bytes} "
        f"new_writes={new_writes} new_bytes={new_bytes} "
        f"new_bytes_each={_write_bytes(store)}"
    )


@pytest.mark.asyncio
async def test_sequential_interactions_keep_writes_and_documents_bounded(
    monkeypatch, _isolated,
):
    store = _isolated
    helper = modes._HelperClient(store.events)
    client = modes._SelfClient(store.events)
    modes._install_helper(monkeypatch, helper)
    previous_completed: dict[str, dict] = {}
    old_writes = 0
    old_bytes = 0
    new_writes = 0
    new_bytes = 0
    interactions = 12
    for index in range(interactions):
        write_start = len(store.writes)
        handle, _helper, _client, _event = await _begin(
            monkeypatch, store, helper=helper, client=client,
            message_id=MSG + index, prompt=f"Sequential prompt {index}",
        )
        assert handle is not None
        answer = f"Sequential answer {index} " + ("B" * 900)
        delivery = await _complete(
            handle, helper, client, prompt=f"Sequential prompt {index}",
            answer=answer,
        )
        assert delivery.success is True
        interaction_writes = store.writes[write_start:]
        new_writes += len(interaction_writes)
        new_bytes += sum(
            len(value.encode("utf-8")) for _key, value in interaction_writes
        )
        states: dict[str, dict] = {}
        for _key, value in interaction_writes:
            record = json.loads(value)["requests"][handle.request_id]
            states[record["status"]] = record
        for state in (
            _registered_snapshot(states["helper_sent"]),
            states["helper_sent"],
            states["delivering"],
            states["completed"],
        ):
            legacy_requests = dict(previous_completed)
            legacy_requests[handle.request_id] = state
            old_bytes += len(_legacy_render(legacy_requests).encode("utf-8"))
            old_writes += 1
        completed = await chat_interaction.get_request(handle.request_id)
        assert completed is not None
        previous_completed[handle.request_id] = copy.deepcopy(completed)
        assert len(_persisted(store)) <= chat_interaction.MAX_RETAINED_COMPLETED
    assert new_writes == interactions * 3
    assert old_writes == interactions * 4
    assert new_writes < old_writes
    assert new_bytes < old_bytes // 4
    print(
        "SEQUENTIAL_RETENTION_MEASUREMENT "
        f"interactions={interactions} "
        f"old_writes={old_writes} old_bytes={old_bytes} "
        f"new_writes={new_writes} new_bytes={new_bytes}"
    )
