"""
Conversation Registry — one active session per (owner, chat).

The registry is the authoritative map from a ``(owner_id, chat_id)`` pair to
the active ``RuntimeSession`` for that conversation. It guarantees that one
owner has at most one live session per Telegram chat: creating a new session
for a pair that already has one returns the existing session.

``chat_id`` defaults to ``0`` for owner-level callers that have no chat
context (for example the persisted-config sync). Such a session is never a
Telegram chat's session, so it can never mix two chats' messages.

The registry is in-memory only. No persistence. No globals. It is
constructed once and injected into the ``ConversationManager``.
"""
from __future__ import annotations

import logging
from typing import Dict, List, Optional, Tuple

from backend.ai.runtime.session import RuntimeSession

logger = logging.getLogger(__name__)


class ConversationRegistry:
    """(owner, chat)-keyed registry of active runtime sessions.

    Methods:
      get_session(owner_id, chat_id)    — Return the active session, or None.
      create_session(owner_id, chat_id) — Create a new session. If one already
                                          exists, it is returned unchanged.
      delete_session(owner_id, chat_id) — Remove a session. Returns True if
                                          one existed.
      list_sessions()                   — Return all active sessions.
    """

    __slots__ = ("_by_key",)

    def __init__(self) -> None:
        self._by_key: Dict[Tuple[int, int], RuntimeSession] = {}

    @staticmethod
    def _key(owner_id: int, chat_id: int = 0) -> Tuple[int, int]:
        return (int(owner_id), int(chat_id or 0))

    def get_session(self, owner_id: int, chat_id: int = 0) -> Optional[RuntimeSession]:
        return self._by_key.get(self._key(owner_id, chat_id))

    def create_session(
        self, owner_id: int, session_id: Optional[str] = None, chat_id: int = 0
    ) -> RuntimeSession:
        key = self._key(owner_id, chat_id)
        existing = self._by_key.get(key)
        if existing is not None:
            logger.debug(
                "ConversationRegistry: reuse existing session '%s' for owner %d chat %d",
                existing.session_id,
                owner_id,
                key[1],
            )
            existing.touch()
            return existing
        session = RuntimeSession.create(
            owner_id=owner_id, session_id=session_id, chat_id=key[1]
        )
        self._by_key[key] = session
        logger.info(
            "ConversationRegistry: created session '%s' for owner %d chat %d",
            session.session_id,
            owner_id,
            key[1],
        )
        return session

    def delete_session(self, owner_id: int, chat_id: int = 0) -> bool:
        key = self._key(owner_id, chat_id)
        if key in self._by_key:
            sid = self._by_key[key].session_id
            del self._by_key[key]
            logger.info(
                "ConversationRegistry: deleted session '%s' for owner %d chat %d",
                sid,
                owner_id,
                key[1],
            )
            return True
        return False

    def list_sessions(self) -> List[RuntimeSession]:
        return list(self._by_key.values())

    def count(self) -> int:
        return len(self._by_key)

    def clear(self) -> None:
        self._by_key.clear()
        logger.info("ConversationRegistry: cleared all sessions")
