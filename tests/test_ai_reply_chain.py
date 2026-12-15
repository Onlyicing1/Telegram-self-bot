"""Recursive reply-chain context for a reply to a NON-AI message.

Contract pinned here:

* a reply walks the replied-to message's ``reply_to`` chain, one bounded
  ``get_messages(chat_id, ids=...)`` read per hop (never a history scan),
* at most 15 messages TOTAL — the replied-to message included,
* the chain is chronological (oldest ancestor first),
* the walk stops at: no parent, the limit, an unavailable message, a hop
  that belongs to another chat, a repeated/cyclic id, a failed read or the
  deadline,
* the AI reply path never walks a chain,
* the prompt renders the chain before the replied-to message, oldest first,
  with the existing per-message and whole-chain text bounds.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.ai.conversation.context_builder import ReplyChainMessage
from backend.ai.conversation.telegram_context import EMPTY_CHAT_CONTEXT

CHAT = -100777
OTHER_CHAT = -100888


def _message(msg_id: int, *, text: str = "", parent_id: int | None = None,
             chat_id: int = CHAT) -> MagicMock:
    message = MagicMock()
    message.id = msg_id
    message.chat_id = chat_id
    message.date = None
    message.media = None
    message.message = text
    message.text = text
    message.caption = ""
    message.reply_to_msg_id = parent_id
    message.sender = None
    message.get_sender = AsyncMock(return_value=None)
    message.get_chat = AsyncMock(return_value=None)
    return message


def _event(reply_message: MagicMock) -> MagicMock:
    event = MagicMock()
    event.raw_text = "summarize this"
    event.get_reply_message = AsyncMock(return_value=reply_message)
    return event


class _ChainClient:
    """Minimal chat-scoped Telegram client: ``messages[(chat_id, id)]``."""

    def __init__(self, messages: dict[tuple[int, int], MagicMock],
                 *, fail_ids: set[int] | None = None) -> None:
        self._messages = messages
        self._fail_ids = set(fail_ids or ())
        self.calls: list[tuple[int, int]] = []

    async def get_messages(self, chat_id=None, ids=None, **kwargs):
        self.calls.append((int(chat_id or 0), int(ids)))
        if ids in self._fail_ids:
            raise RuntimeError("telegram read failed")
        return self._messages.get((int(chat_id or 0), int(ids)))


def _client(*messages: MagicMock, fail_ids: set[int] | None = None) -> _ChainClient:
    return _ChainClient(
        {(message.chat_id, message.id): message for message in messages},
        fail_ids=fail_ids,
    )


async def _extract(reply: MagicMock, client) -> object:
    from backend.bot.handlers.ai_unified import _extract_reply_context

    _, reply_ctx, error = await _extract_reply_context(
        _event(reply), client, "summarize this"
    )
    assert error == ""
    return reply_ctx


# ── Multi-level chains, ordering, limit ───────────────────────────────────


@pytest.mark.asyncio
async def test_multi_level_chain_is_returned_oldest_first():
    reply = _message(100, text="the replied text", parent_id=99)
    mid = _message(99, text="middle", parent_id=98)
    root = _message(98, text="root", parent_id=None)
    client = _client(reply, mid, root)

    ctx = await _extract(reply, client)

    assert [item.message_id for item in ctx.reply_chain] == [98, 99]
    assert [item.text for item in ctx.reply_chain] == ["root", "middle"]
    # The nearest ancestor still fills the single-parent fields.
    assert ctx.parent_message_id == 99
    assert ctx.parent_text_preview == "middle"
    # One read per hop, always inside the request's own chat.
    assert client.calls == [(CHAT, 99), (CHAT, 98)]


@pytest.mark.asyncio
async def test_chain_never_exceeds_fifteen_messages_total():
    reply = _message(500, text="the replied text", parent_id=499)
    ancestors = [_message(i, text=f"m{i}", parent_id=i - 1) for i in range(499, 400, -1)]
    client = _client(reply, *ancestors)

    ctx = await _extract(reply, client)

    # 14 ancestors + the replied-to message = 15 messages total.
    assert len(ctx.reply_chain) == 14
    assert len(client.calls) == 14
    assert all(chat_id == CHAT for chat_id, _ in client.calls)
    # Nearest first in retrieval, oldest first in the chain.
    assert ctx.reply_chain[-1].message_id == 499
    assert ctx.reply_chain[0].message_id == 486


# ── Stop conditions ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_chain_stops_at_a_missing_parent():
    reply = _message(100, text="the replied text", parent_id=99)
    mid = _message(99, text="middle", parent_id=98)  # 98 is unavailable
    client = _client(reply, mid)

    ctx = await _extract(reply, client)

    assert [item.message_id for item in ctx.reply_chain] == [99]
    assert client.calls == [(CHAT, 99), (CHAT, 98)]


@pytest.mark.asyncio
async def test_chain_stops_on_a_cycle():
    reply = _message(100, text="the replied text", parent_id=99)
    first = _message(99, text="first", parent_id=98)
    second = _message(98, text="second", parent_id=99)  # back to 99
    client = _client(reply, first, second)

    ctx = await _extract(reply, client)

    assert [item.message_id for item in ctx.reply_chain] == [98, 99]
    assert len(client.calls) == 2


@pytest.mark.asyncio
async def test_a_self_referencing_reply_does_not_fetch_itself():
    reply = _message(100, text="the replied text", parent_id=100)
    client = _client(reply)

    ctx = await _extract(reply, client)

    assert ctx.reply_chain == ()
    assert client.calls == []


@pytest.mark.asyncio
async def test_chain_never_crosses_into_another_chat():
    reply = _message(100, text="the replied text", parent_id=99)
    foreign = _message(99, text="another chat's message", parent_id=98,
                       chat_id=OTHER_CHAT)
    client = _client(reply, foreign)

    ctx = await _extract(reply, client)

    assert ctx.reply_chain == ()
    assert ctx.parent_message_id == 0
    assert client.calls == [(CHAT, 99)]


@pytest.mark.asyncio
async def test_a_failed_hop_keeps_the_chain_read_so_far():
    reply = _message(100, text="the replied text", parent_id=99)
    mid = _message(99, text="middle", parent_id=98)
    root = _message(98, text="root", parent_id=None)
    client = _client(reply, mid, root, fail_ids={98})

    ctx = await _extract(reply, client)

    assert [item.message_id for item in ctx.reply_chain] == [99]
    assert ctx.text_preview == "the replied text"


@pytest.mark.asyncio
async def test_no_parent_means_no_telegram_read():
    reply = _message(100, text="the replied text", parent_id=None)
    client = _client(reply)

    ctx = await _extract(reply, client)

    assert ctx.reply_chain == ()
    assert client.calls == []


@pytest.mark.asyncio
async def test_ai_reply_never_walks_a_chain():
    from backend.ai.context.reply_resolver import get_resolver

    get_resolver().clear()
    get_resolver().register(
        telegram_msg_id=100, chat_id=CHAT, session_id="s", role="assistant",
        content="an AI answer",
    )
    try:
        reply = _message(100, text="the replied text", parent_id=99)
        client = _client(reply, _message(99, text="parent"))
        ctx = await _extract(reply, client)
    finally:
        get_resolver().clear()

    assert ctx.is_ai_message is True
    assert ctx.reply_chain == ()
    assert client.calls == []


# ── Bounds and rendering ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_chain_text_is_bounded_and_keeps_the_nearest_ancestors():
    reply = _message(100, text="the replied text", parent_id=99)
    ancestors = [
        _message(i, text=f"{i}-" + "x" * 1000, parent_id=i - 1)
        for i in range(99, 85, -1)
    ]
    client = _client(reply, *ancestors)

    ctx = await _extract(reply, client)

    total = sum(len(item.text) for item in ctx.reply_chain)
    assert total <= 7000
    assert all(len(item.text) <= 700 for item in ctx.reply_chain)
    assert ctx.reply_chain[-1].message_id == 99
    assert ctx.reply_chain[0].message_id > 85


def _render(ctx_reply) -> str:
    from backend.ai.prompt.builder import PromptBuilder

    context = SimpleNamespace(
        state=SimpleNamespace(value="idle"),
        current_flow="",
        telegram_chat=EMPTY_CHAT_CONTEXT,
        reply=ctx_reply,
        history=[],
    )
    return PromptBuilder()._render_conversation_state(context)


def test_prompt_renders_the_chain_oldest_first_before_the_replied_message():
    from backend.ai.conversation.context_builder import ReplyContext

    reply = ReplyContext(
        exists=True,
        message_id=100,
        chat_id=CHAT,
        sender_name="Ali",
        text_preview="the replied text",
        reply_chain=(
            ReplyChainMessage(message_id=98, text="root"),
            ReplyChainMessage(message_id=99, text="middle", media_type="Photo"),
        ),
    )

    rendered = _render(reply)

    chain_at = rendered.index("[Reply Chain]")
    context_at = rendered.index("[Reply Context]")
    assert chain_at < context_at
    assert rendered.index("root") < rendered.index("middle")
    assert "98" in rendered and "99" in rendered and "[Photo] middle" in rendered


def test_prompt_falls_back_to_the_single_parent_block():
    from backend.ai.conversation.context_builder import ReplyContext

    reply = ReplyContext(
        exists=True,
        message_id=100,
        chat_id=CHAT,
        text_preview="the replied text",
        parent_message_id=99,
        parent_text_preview="middle",
    )

    rendered = _render(reply)

    assert "[Parent Message]" in rendered
    assert "[Reply Chain]" not in rendered
