"""AI message-history restoration — newest page, chronological order.

Production defect: ``persistence._get_messages_sync`` ordered by
``created_at`` ASCENDING with a bounded limit, so ``ConversationManager``
restored the FIRST 50 messages a session ever wrote. After a restart (or the
30-minute idle reap) the model was fed the beginning of the conversation and
lost the recent turns.

These tests pin the fixed contract:

* the database query asks for the NEWEST page (descending ``created_at``),
* the fetched page is reversed before it is returned,
* more than 50 persisted messages still restore the newest 50, oldest first,
* roles, content and token counts survive restoration unchanged,
* another session's rows never leak into the restored history.
"""
from __future__ import annotations

import pytest

from backend.ai import persistence
from backend.ai.runtime.manager import ConversationManager

SESSION = "owner-7"


def _timestamp(index: int) -> str:
    """A distinct, sortable ISO timestamp for row ``index``."""
    return f"2026-01-01T00:00:00.{index:06d}+00:00"


def _row(index: int, session_id: str = SESSION) -> dict:
    return {
        "id": index,
        "session_id": session_id,
        "owner_id": 7,
        "role": "user" if index % 2 else "assistant",
        "content": f"message-{index:03d}",
        "token_count": (index % 7) + 1,
        "provider": "scripted",
        "model": "m1",
        "created_at": _timestamp(index),
    }


class _FakeResponse:
    def __init__(self, data: list[dict]) -> None:
        self.data = data


class _FakeQuery:
    """Minimal PostgREST-shaped query that records the calls it receives."""

    def __init__(self, rows: list[dict], calls: list[tuple]) -> None:
        self._rows = rows
        self._calls = calls
        self._filters: dict[str, object] = {}
        self._order: tuple[str, bool] | None = None
        self._limit: int | None = None

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, column: str, value: object):
        self._filters[column] = value
        return self

    def order(self, column: str, desc: bool = False):
        self._calls.append(("order", column, desc))
        self._order = (column, desc)
        return self

    def limit(self, value: int):
        self._calls.append(("limit", value))
        self._limit = value
        return self

    def execute(self) -> _FakeResponse:
        rows = [
            row for row in self._rows
            if all(row.get(column) == value for column, value in self._filters.items())
        ]
        if self._order is not None:
            column, desc = self._order
            rows = sorted(rows, key=lambda row: row[column], reverse=desc)
        if self._limit is not None:
            rows = rows[: self._limit]
        return _FakeResponse(rows)


class _FakeDb:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows
        self.calls: list[tuple] = []

    def table(self, _name: str) -> _FakeQuery:
        return _FakeQuery(self.rows, self.calls)


def _mixed_rows(count: int = 120) -> list[dict]:
    """``count`` session rows plus older noise from another session."""
    rows = [_row(index, session_id="owner-other") for index in range(1, 6)]
    rows.extend(_row(index) for index in range(1, count + 1))
    return rows


@pytest.fixture
def fake_db(monkeypatch):
    """Route the real persistence read path at an in-process fake database."""
    db = _FakeDb(_mixed_rows())
    monkeypatch.setattr(persistence, "_get_db", lambda: db)

    async def _direct(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(persistence, "_run_sync", _direct)
    return db


# ── The query contract ──────────────────────────────────────────────────────


def test_the_query_requests_the_newest_page_and_returns_it_oldest_first(fake_db):
    rows = persistence._get_messages_sync(SESSION, limit=50)

    assert ("order", "created_at", True) in fake_db.calls
    assert ("limit", 50) in fake_db.calls
    # Newest 50 of 120, reversed into chronological order.
    assert [row["content"] for row in rows] == [
        f"message-{index:03d}" for index in range(71, 121)
    ]
    assert rows[0]["created_at"] < rows[-1]["created_at"]


@pytest.mark.asyncio
async def test_get_messages_returns_the_newest_window_in_chronological_order(fake_db):
    rows = await persistence.get_messages(SESSION, limit=50)

    assert len(rows) == 50
    assert rows[0]["content"] == "message-071"
    assert rows[-1]["content"] == "message-120"
    assert all(row["session_id"] == SESSION for row in rows)
    assert [row["created_at"] for row in rows] == sorted(
        row["created_at"] for row in rows
    )


@pytest.mark.asyncio
async def test_a_short_history_is_returned_whole_and_in_order(fake_db, monkeypatch):
    short = _FakeDb([_row(index) for index in range(1, 6)])
    monkeypatch.setattr(persistence, "_get_db", lambda: short)

    rows = await persistence.get_messages(SESSION, limit=50)

    assert [row["content"] for row in rows] == [
        "message-001", "message-002", "message-003", "message-004", "message-005",
    ]


@pytest.mark.asyncio
async def test_an_empty_session_returns_no_rows(fake_db, monkeypatch):
    empty = _FakeDb([])
    monkeypatch.setattr(persistence, "_get_db", lambda: empty)

    assert await persistence.get_messages(SESSION, limit=50) == []


# ── What actually reaches the RAM session ──────────────────────────────────


@pytest.mark.asyncio
async def test_restore_history_loads_the_newest_50_oldest_first(fake_db):
    manager = ConversationManager()
    manager.create_session(7, session_id=SESSION)

    loaded = await manager.restore_history(7, SESSION)

    session = manager.get_session(7)
    items = session.conversation_history.all_items()
    assert loaded == 50
    assert len(items) == 50
    assert items[0].content == "message-071"
    assert items[-1].content == "message-120"
    assert all(item.content != "message-001" for item in items)
    # Roles, content and token counts are carried over unchanged.
    for index, item in zip(range(71, 121), items):
        assert item.role == ("user" if index % 2 else "assistant")
        assert item.content == f"message-{index:03d}"
        assert item.estimated_tokens == (index % 7) + 1


@pytest.mark.asyncio
async def test_restore_history_never_mixes_another_session(fake_db):
    manager = ConversationManager()
    manager.create_session(7, session_id=SESSION)

    await manager.restore_history(7, SESSION)

    items = manager.get_session(7).conversation_history.all_items()
    assert all(item.content.startswith("message-") for item in items)
    assert len(items) == 50
