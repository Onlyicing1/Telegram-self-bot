"""Chat-scoped conversation history and chat-scoped reply resolution.

Production defect: every AI request of one owner used the single session
``owner-<id>`` and the reply resolver mapped only a bare Telegram message
id. Telegram message ids are unique only INSIDE one chat, so two chats of
the same owner could read each other's history and resolve each other's
reply targets.

These tests pin the fixed contract:

* one session per ``(owner, chat)``; two chats never share history,
* the handler's persisted identity is stable and chat-scoped,
* the reply resolver keys on ``(chat_id, message_id)``,
* a reply to a NON-AI message carries the actual bounded text plus its
  reply_to chain (oldest first, bounded; see ``test_ai_reply_chain``),
* pre-scoping ``owner-<id>`` history is retained in the database and is
  never restored or misattributed to a chat,
* the newest-50 restoration order is intact per chat.
"""
from __future__ import annotations

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.ai import persistence
from backend.ai.context.reply_resolver import ReplyResolver
from backend.ai.runtime.manager import ConversationManager
from tests.test_ai_history_restore import _FakeDb, _row

OWNER = 7
CHAT_A = -100111
CHAT_B = -100222


# ── 1. History isolation between two chats of one owner ────────────────────


@pytest.mark.asyncio
async def test_two_chats_of_one_owner_never_share_history():
    manager = ConversationManager()
    manager.add_user_message(OWNER, "message from chat A", chat_id=CHAT_A)
    manager.add_user_message(OWNER, "message from chat B", chat_id=CHAT_B)

    session_a = manager.get_session(OWNER, chat_id=CHAT_A)
    session_b = manager.get_session(OWNER, chat_id=CHAT_B)
    assert session_a is not None and session_b is not None
    assert session_a is not session_b
    assert session_a.session_id != session_b.session_id
    assert session_a.chat_id == CHAT_A
    assert session_b.chat_id == CHAT_B

    history_a = manager.get_history(OWNER, n=20, chat_id=CHAT_A)
    history_b = manager.get_history(OWNER, n=20, chat_id=CHAT_B)
    assert [item.content for item in history_a] == ["message from chat A"]
    assert [item.content for item in history_b] == ["message from chat B"]


def test_the_handler_builds_one_stable_identity_per_chat():
    from backend.bot.handlers.ai_unified import _conversation_session_id

    assert _conversation_session_id(OWNER, CHAT_A) == f"owner-{OWNER}-chat-{CHAT_A}"
    assert _conversation_session_id(OWNER, CHAT_B) == f"owner-{OWNER}-chat-{CHAT_B}"
    # Stable across calls and restarts, and never the old owner-wide id.
    assert _conversation_session_id(OWNER, CHAT_A) == _conversation_session_id(OWNER, CHAT_A)
    assert _conversation_session_id(OWNER, CHAT_A) != f"owner-{OWNER}"


# ── 2. Reply resolver: same message id, different chats ────────────────────


def test_same_message_id_in_different_chats_resolves_independently():
    resolver = ReplyResolver()
    resolver.register(
        telegram_msg_id=500, chat_id=CHAT_A, session_id="s-a",
        role="assistant", content="answer for chat A",
    )
    resolver.register(
        telegram_msg_id=500, chat_id=CHAT_B, session_id="s-b",
        role="assistant", content="answer for chat B",
    )

    a = resolver.resolve(500, chat_id=CHAT_A)
    b = resolver.resolve(500, chat_id=CHAT_B)
    assert a is not None and b is not None
    assert a.content == "answer for chat A"
    assert b.content == "answer for chat B"
    assert resolver.resolve(500, chat_id=-100333) is None


def test_resolution_requires_the_same_chat_not_only_the_same_id():
    resolver = ReplyResolver()
    resolver.register(
        telegram_msg_id=700, chat_id=CHAT_A, session_id="s", role="assistant",
        content="only chat A",
    )
    assert resolver.resolve(700, chat_id=CHAT_B) is None


# ── 3. Reply to a NON-AI message: actual text + ordered reply chain ────────


def _reply_message(*, msg_id: int = 300, text: str = "the replied text",
                   parent_id: int | None = None) -> MagicMock:
    message = MagicMock()
    message.id = msg_id
    message.chat_id = CHAT_A
    message.date = None
    message.media = None
    message.message = text
    message.text = text
    message.caption = ""
    message.reply_to_msg_id = parent_id
    message.get_sender = AsyncMock(return_value=None)
    message.get_chat = AsyncMock(return_value=None)
    return message


def _event(reply_message: MagicMock) -> MagicMock:
    event = MagicMock()
    event.raw_text = "summarize this"
    event.get_reply_message = AsyncMock(return_value=reply_message)
    return event


@pytest.mark.asyncio
async def test_non_ai_reply_carries_the_actual_text_not_a_200_char_snippet():
    from backend.bot.handlers.ai_unified import _extract_reply_context

    long_text = "x" * 500
    _, reply_ctx, error = await _extract_reply_context(
        _event(_reply_message(text=long_text)), None, "summarize this"
    )

    assert error == ""
    assert reply_ctx.is_ai_message is False
    assert reply_ctx.text_preview == long_text


@pytest.mark.asyncio
async def test_non_ai_reply_reads_the_parent_chain_in_order():
    from backend.bot.handlers.ai_unified import _extract_reply_context

    reply = _reply_message(text="the replied text", parent_id=42)
    parent = _reply_message(msg_id=42, text="the parent text", parent_id=1)
    root = _reply_message(msg_id=1, text="the root text", parent_id=None)
    client = MagicMock()
    client.get_messages = AsyncMock(side_effect=lambda chat_id, ids: {
        42: parent, 1: root,
    }.get(ids))

    _, reply_ctx, error = await _extract_reply_context(
        _event(reply), client, "summarize this"
    )

    assert error == ""
    assert [item.message_id for item in reply_ctx.reply_chain] == [1, 42]
    assert [item.text for item in reply_ctx.reply_chain] == [
        "the root text", "the parent text",
    ]
    assert reply_ctx.parent_message_id == 42
    assert reply_ctx.parent_text_preview == "the parent text"
    assert [call.kwargs["ids"] for call in client.get_messages.await_args_list] == [42, 1]


@pytest.mark.asyncio
async def test_ai_message_reply_makes_no_parent_fetch():
    from backend.ai.context.reply_resolver import get_resolver
    from backend.bot.handlers.ai_unified import _extract_reply_context

    get_resolver().clear()
    get_resolver().register(
        telegram_msg_id=300, chat_id=CHAT_A, session_id="s", role="assistant",
        content="an AI answer",
    )
    try:
        client = MagicMock()
        client.get_messages = AsyncMock()
        _, reply_ctx, error = await _extract_reply_context(
            _event(_reply_message(msg_id=300, parent_id=42)), client, "explain"
        )
    finally:
        get_resolver().clear()

    assert error == ""
    assert reply_ctx.is_ai_message is True
    assert reply_ctx.ai_content == "an AI answer"
    client.get_messages.assert_not_awaited()


@pytest.mark.asyncio
async def test_parent_fetch_failure_degrades_without_breaking_the_reply():
    from backend.bot.handlers.ai_unified import _extract_reply_context

    client = MagicMock()
    client.get_messages = AsyncMock(side_effect=RuntimeError("telegram down"))

    _, reply_ctx, error = await _extract_reply_context(
        _event(_reply_message(parent_id=42)), client, "summarize this"
    )

    assert error == ""
    assert reply_ctx.parent_message_id == 0
    assert reply_ctx.text_preview == "the replied text"


# ── 4. Legacy owner-wide history: retained, never misattributed ────────────


@pytest.fixture
def fake_db(monkeypatch):
    db = _FakeDb([])
    monkeypatch.setattr(persistence, "_get_db", lambda: db)

    async def _direct(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(persistence, "_run_sync", _direct)
    return db


@pytest.mark.asyncio
async def test_legacy_owner_history_is_kept_but_not_restored(fake_db, caplog):
    session_id = f"owner-{OWNER}-chat-{CHAT_A}"
    legacy = _row(1, session_id=f"owner-{OWNER}")
    fake_db.rows.append(legacy)

    manager = ConversationManager()
    manager.create_session(OWNER, session_id=session_id, chat_id=CHAT_A)

    with caplog.at_level(logging.WARNING):
        loaded = await manager.restore_history(
            OWNER, session_id, chat_id=CHAT_A
        )

    assert loaded == 0
    assert manager.get_history(OWNER, chat_id=CHAT_A) == []
    # The row is still there, untouched: retained, not deleted or moved.
    assert fake_db.rows == [legacy]
    assert "AI_HISTORY_LEGACY_RETAINED" in caplog.text


# ── 5. Newest-50 restoration stays per chat and chronological ──────────────


@pytest.mark.asyncio
async def test_restore_reads_only_the_requested_chats_newest_50(fake_db):
    session_a = f"owner-{OWNER}-chat-{CHAT_A}"
    session_b = f"owner-{OWNER}-chat-{CHAT_B}"
    fake_db.rows.extend(_row(index, session_id=session_a) for index in range(1, 61))
    fake_db.rows.extend(_row(index, session_id=session_b) for index in range(1, 61))

    manager = ConversationManager()
    manager.create_session(OWNER, session_id=session_a, chat_id=CHAT_A)
    manager.create_session(OWNER, session_id=session_b, chat_id=CHAT_B)

    loaded_a = await manager.restore_history(OWNER, session_a, chat_id=CHAT_A)
    loaded_b = await manager.restore_history(OWNER, session_b, chat_id=CHAT_B)

    history_a = manager.get_history(OWNER, n=50, chat_id=CHAT_A)
    history_b = manager.get_history(OWNER, n=50, chat_id=CHAT_B)
    assert loaded_a == loaded_b == 50
    # Newest 50 of each chat, oldest first, and no cross-chat content.
    assert [item.content for item in history_a] == [
        f"message-{index:03d}" for index in range(11, 61)
    ]
    assert [item.content for item in history_b] == [
        f"message-{index:03d}" for index in range(11, 61)
    ]
