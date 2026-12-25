"""Durable global content/summary language setting.

Stored in the existing ``bot_settings`` JSON document store through
``settings_document_state`` / ``settings_document_write``.  No table, column
or migration is required.  A failed read or write is reported to the caller;
when Supabase is configured the store never silently falls back to process
memory.
"""
from __future__ import annotations

import asyncio
import json
import logging
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

from backend.ai import language as language_ai
from backend.db import client as db_client

logger = logging.getLogger(__name__)

DOCUMENT_KEY = "ai_content_language:v1"
SCHEMA_VERSION = 1

_lock = asyncio.Lock()
_loaded = False
_readable = False
_language = ""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _owner_id() -> int:
    try:
        from backend.helper.inline_engine import get_owner_id
        return int(get_owner_id() or 0)
    except Exception:
        return 0


def _normalize(value: Any) -> str:
    try:
        return language_ai.normalize(value)
    except language_ai.LanguageError:
        return ""


def _parse(document: str | None) -> tuple[str, bool]:
    """Return ``(language_code, document_present)``."""
    if not isinstance(document, str) or not document.strip():
        return "", False
    try:
        payload = json.loads(document)
    except (TypeError, ValueError):
        return "", True
    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        return "", True
    raw = payload.get("language", "")
    if not isinstance(raw, str):
        return "", True
    return _normalize(raw), True


def _render(code: str) -> str:
    return json.dumps(
        {
            "schema_version": SCHEMA_VERSION,
            "language": code,
            "updated_at": _now(),
        },
        separators=(",", ":"),
        sort_keys=True,
    )


def _mirror_preferences(owner_id: int, code: str) -> None:
    """Keep the existing preferences snapshot in step with the durable value."""
    try:
        from backend.ai.database.manager import get_repository_manager
        target = int(owner_id or 0) or _owner_id()
        if target <= 0:
            return
        get_repository_manager().preferences.update(
            target, {"language": code or language_ai.DEFAULT_CODE}
        )
    except Exception as exc:  # noqa: BLE001 — mirroring never breaks the setting
        logger.warning("[CONTENT_LANGUAGE] preference mirror failed: %s", type(exc).__name__)


async def _load_locked(owner_id: int = 0) -> dict[str, Any]:
    global _loaded, _readable, _language
    try:
        raw, readable = await db_client.settings_document_state(DOCUMENT_KEY)
    except Exception as exc:  # noqa: BLE001 — unreadable stays fail-closed
        logger.warning("[CONTENT_LANGUAGE] read failed: %s", type(exc).__name__)
        raw, readable = None, False
    if readable:
        code, present = _parse(raw)
        _language = code
        _readable = True
        if present:
            _mirror_preferences(owner_id, code)
    else:
        _language = ""
        _readable = False
    _loaded = True
    logger.info(
        "[CONTENT_LANGUAGE] loaded readable=%s language=%s",
        _readable, _language or "(default)",
    )
    return snapshot()


def snapshot() -> dict[str, Any]:
    try:
        from backend.db import client as db_client_local
        configured = bool(db_client_local._check_available())
    except Exception:
        configured = False
    if not _readable:
        note = (
            "Unavailable: the stored content language could not be read; "
            "changes are disabled."
        )
    elif configured:
        note = "Saved in the bot_settings document store."
    else:
        note = (
            "Saved in the bot_settings store; held in memory for this process "
            "because Supabase is not configured."
        )
    return {
        "loaded": _loaded,
        "readable": _readable,
        "language": _language,
        "document_key": DOCUMENT_KEY,
        "storage_note": note,
    }


def current() -> dict[str, Any]:
    return deepcopy(snapshot())


def current_code() -> str:
    return _language


def is_loaded() -> bool:
    return _loaded


def is_readable() -> bool:
    return _readable


def reset_for_tests() -> None:
    global _loaded, _readable, _language
    _loaded = False
    _readable = False
    _language = ""


async def load(owner_id: int = 0) -> dict[str, Any]:
    """Force one durable read; used at startup and by tests."""
    async with _lock:
        return await _load_locked(owner_id)


async def ensure_loaded(owner_id: int = 0) -> dict[str, Any]:
    if _loaded:
        return current()
    async with _lock:
        if not _loaded:
            await _load_locked(owner_id)
        return current()


async def set_language(value: Any, owner_id: int = 0) -> tuple[bool, str]:
    """Persist the global language; return ``(saved, visible_detail)``."""
    global _loaded, _readable, _language
    if not isinstance(value, str):
        return False, "Choose a supported language."
    try:
        code = language_ai.normalize(value) or language_ai.DEFAULT_CODE
    except language_ai.LanguageError:
        return False, "Choose a supported language."
    async with _lock:
        if not _loaded:
            await _load_locked(owner_id)
        if not _readable:
            return False, "The stored content language could not be read; nothing changed."
        if _language == code:
            return True, "Saved."
        written = await db_client.settings_document_write(DOCUMENT_KEY, _render(code))
        if not written:
            return False, "The settings store refused the write; nothing changed."
        _language = code
        _loaded = True
        _mirror_preferences(owner_id, code)
    logger.info("[CONTENT_LANGUAGE] language=%s", code)
    return True, "Saved."
