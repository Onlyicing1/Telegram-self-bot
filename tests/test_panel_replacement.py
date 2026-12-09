"""Generic panel replacement still works for a text panel.

The Appearance panel-image feature used to drive message replacement; that
feature is gone, but the lifecycle's replacement itself is retained and must
keep its create-first, delete-old-after contract exactly once.
"""
from __future__ import annotations

import pytest

from backend.helper import inline_engine
from backend.helper import lifecycle as lifecycle_mod
from backend.services import settings_service

CHAT = -1001234567890
OLD = 700
NEW = 701
OWNER = 4242


class _Client:
    def __init__(self):
        self.deleted: list[tuple[int, list[int]]] = []

    async def delete_messages(self, chat_id, ids):
        self.deleted.append((chat_id, list(ids)))


@pytest.mark.asyncio
async def test_replace_panel_creates_first_and_deletes_the_old_text_panel(monkeypatch):
    client = _Client()
    manager = lifecycle_mod.PanelLifecycleManager()
    manager.configure(client, OWNER)
    monkeypatch.setattr(settings_service, "is_auto_close_enabled", lambda: False)

    calls: list[tuple[int, str]] = []

    async def _trigger(self_client, chat_id, query):
        calls.append((chat_id, query))
        return True, CHAT, NEW, "inline-new"

    monkeypatch.setattr(inline_engine, "trigger", _trigger)

    replaced = await manager.replace_panel(CHAT, OLD, "settings")

    assert replaced is True
    assert calls == [(CHAT, "settings")]
    assert manager.sessions.get(CHAT, NEW) is not None
    assert manager.sessions.get(CHAT, OLD) is None
    assert client.deleted == [(CHAT, [OLD])]
