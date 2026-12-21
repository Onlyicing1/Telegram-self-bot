"""Per-chat AI interaction mode settings.

Global default plus independent per-chat overrides. Persisted as ONE bounded
JSON document in the existing durable ``bot_settings`` key/value store via
``backend.db.client.settings_document_state`` / ``settings_document_write``.
No new table, column or migration is introduced.

Modes:
  ``edit``    — Edit / Standard: the existing edit-in-place response behavior.
  ``replace`` — Replace / Helper Panel: the request is registered, the original
                message is removed only after the Helper Bot has a message,
                and the answer is shown through the Helper Bot.
  ``hybrid``  — Hybrid / Companion Panel: the original message and normal
                response are preserved; the Helper Bot adds companion controls
                and source buttons.

A per-chat override can be cleared (``inherit``) so the chat uses the global
default. The number of configured chats is not capped by an arbitrary fixed
limit; only each chat's title is bounded.
"""
from __future__ import annotations

import asyncio
import json
import logging
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any

from backend.db import client as db_client

logger = logging.getLogger(__name__)

DOCUMENT_KEY = "ai_chat_interaction_mode:v1"
SCHEMA_VERSION = 1

MODE_EDIT = "edit"
MODE_REPLACE = "replace"
MODE_HYBRID = "hybrid"
MODE_INHERIT = "inherit"

MODES: tuple[str, ...] = (MODE_EDIT, MODE_REPLACE, MODE_HYBRID)

SHORT_LABELS: dict[str, str] = {
    MODE_EDIT: "Edit",
    MODE_REPLACE: "Replace",
    MODE_HYBRID: "Hybrid",
}

LONG_LABELS: dict[str, str] = {
    MODE_EDIT: "Edit / Standard",
    MODE_REPLACE: "Replace / Helper Panel",
    MODE_HYBRID: "Hybrid / Companion Panel",
}

DEFAULTS: dict[str, Any] = {"default": MODE_EDIT}
MAX_TITLE_CHARS = 160

_lock = asyncio.Lock()
_loaded = False
_readable = False
_cache: dict[str, Any] = {"default": MODE_EDIT, "chats": {}}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def mode_label(mode: Any, *, long: bool = False) -> str:
    key = str(mode or "").strip().lower()
    if key == MODE_INHERIT:
        return "Inherit / Default"
    table = LONG_LABELS if long else SHORT_LABELS
    return table.get(key, "Edit / Standard" if long else "Edit")


def normalize_mode(value: Any, *, allow_inherit: bool = False) -> str:
    key = str(value or "").strip().lower()
    if allow_inherit and key in (MODE_INHERIT, "default"):
        return MODE_INHERIT
    if key in MODES:
        return key
    return ""


def _valid_chat_id(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    try:
        return int(value) != 0
    except (TypeError, ValueError):
        return False


def _clean_title(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.replace("\x00", " ").split())
    return text[:MAX_TITLE_CHARS]


def _empty_cache() -> dict[str, Any]:
    return {"default": MODE_EDIT, "chats": {}}


def _parse(document: str | None) -> dict[str, Any]:
    """Validate one stored document; anything invalid falls back safely."""
    if not isinstance(document, str) or not document.strip():
        return _empty_cache()
    try:
        payload = json.loads(document)
    except (TypeError, ValueError):
        return _empty_cache()
    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        return _empty_cache()
    default = normalize_mode(payload.get("default"))
    if default not in MODES:
        default = MODE_EDIT
    chats: dict[str, dict[str, Any]] = {}
    raw_chats = payload.get("chats")
    if isinstance(raw_chats, dict):
        for raw_chat_id, raw_entry in raw_chats.items():
            if not _valid_chat_id(raw_chat_id):
                continue
            if not isinstance(raw_entry, dict):
                continue
            mode = normalize_mode(raw_entry.get("mode"))
            if mode not in MODES:
                continue
            try:
                chat_id = int(raw_chat_id)
            except (TypeError, ValueError):
                continue
            chats[str(chat_id)] = {
                "mode": mode,
                "title": _clean_title(raw_entry.get("title")),
                "updated_at": str(raw_entry.get("updated_at") or "")[:64],
            }
    return {"default": default, "chats": chats}


def _render_document(cache: dict[str, Any]) -> str:
    document = {
        "schema_version": SCHEMA_VERSION,
        "default": cache["default"],
        "chats": cache["chats"],
        "updated_at": _now(),
    }
    return json.dumps(document, separators=(",", ":"), sort_keys=True)


async def _load_locked() -> None:
    global _loaded, _readable, _cache
    try:
        raw, readable = await db_client.settings_document_state(DOCUMENT_KEY)
    except Exception as exc:  # noqa: BLE001 — unreadable stays fail-safe
        logger.warning("[AI_CHAT_MODE] read failed: %s", type(exc).__name__)
        raw, readable = None, False
    _cache = _parse(raw) if readable else _empty_cache()
    _readable = bool(readable)
    _loaded = True
    logger.info(
        "AI_CHAT_MODE loaded readable=%s default=%s chats=%d",
        _readable, _cache["default"], len(_cache["chats"]),
    )


async def load() -> dict[str, Any]:
    """Force one durable read and return the current snapshot."""
    async with _lock:
        await _load_locked()
        return deepcopy(_cache)


async def ensure_loaded() -> dict[str, Any]:
    global _loaded
    if _loaded:
        return current()
    async with _lock:
        if not _loaded:
            await _load_locked()
        return deepcopy(_cache)


def current() -> dict[str, Any]:
    return deepcopy(_cache)


def is_loaded() -> bool:
    return _loaded


def reset_for_tests() -> None:
    global _loaded, _readable, _cache
    _loaded = False
    _readable = False
    _cache = _empty_cache()


def resolve_cached(chat_id: Any) -> dict[str, Any]:
    """Resolve the effective mode from the current in-memory snapshot."""
    default = _cache.get("default", MODE_EDIT)
    if default not in MODES:
        default = MODE_EDIT
    override = _cache.get("chats", {}).get(str(int(chat_id))) if _valid_chat_id(chat_id) else None
    override_mode = override.get("mode") if isinstance(override, dict) else ""
    if override_mode in MODES:
        return {
            "mode": override_mode,
            "source": "chat",
            "default": default,
            "override": override_mode,
        }
    return {
        "mode": default,
        "source": "default",
        "default": default,
        "override": "",
    }


async def resolve_mode(chat_id: Any) -> dict[str, Any]:
    """The effective mode snapshot for one request.

    Never raises. A store failure resolves to the compiled default (edit).
    """
    try:
        await ensure_loaded()
    except Exception as exc:  # noqa: BLE001 — a mode read never breaks a request
        logger.warning("[AI_CHAT_MODE] ensure_loaded failed: %s", type(exc).__name__)
    return resolve_cached(chat_id)


async def set_default(mode: Any) -> tuple[bool, str]:
    """Set the global default interaction mode."""
    global _loaded, _readable, _cache
    normalized = normalize_mode(mode)
    if normalized not in MODES:
        return False, "Choose Edit, Replace or Hybrid."
    async with _lock:
        if not _loaded:
            await _load_locked()
        if not _readable:
            return False, "The stored interaction modes could not be read; nothing changed."
        updated = deepcopy(_cache)
        if updated.get("default") == normalized:
            return True, "Saved."
        updated["default"] = normalized
        written = await db_client.settings_document_write(
            DOCUMENT_KEY, _render_document(updated)
        )
        if not written:
            return False, "The settings store refused the write; nothing changed."
        _cache = updated
        _loaded = True
    logger.info("AI_CHAT_MODE default=%s", normalized)
    return True, "Saved."


async def set_chat_mode(
    chat_id: Any, mode: Any, *, title: str = ""
) -> tuple[bool, str]:
    """Set or clear (``inherit``) one chat's override."""
    global _loaded, _readable, _cache
    if not _valid_chat_id(chat_id):
        return False, "Unknown chat."
    normalized = normalize_mode(mode, allow_inherit=True)
    if not normalized:
        return False, "Choose Edit, Replace, Hybrid or Inherit."
    chat_key = str(int(chat_id))
    async with _lock:
        if not _loaded:
            await _load_locked()
        if not _readable:
            return False, "The stored interaction modes could not be read; nothing changed."
        updated = deepcopy(_cache)
        chats = updated.setdefault("chats", {})
        if normalized == MODE_INHERIT:
            if chat_key not in chats:
                return True, "This chat already uses the default."
            chats.pop(chat_key, None)
            written = await db_client.settings_document_write(
                DOCUMENT_KEY, _render_document(updated)
            )
            if not written:
                return False, "The settings store refused the write; nothing changed."
            _cache = updated
            _loaded = True
            logger.info("AI_CHAT_MODE chat=%s override=inherit", chat_key)
            return True, "This chat now uses the default."
        cleaned_title = _clean_title(title)
        existing = chats.get(chat_key) if isinstance(chats.get(chat_key), dict) else {}
        if existing.get("mode") == normalized and (
            not cleaned_title or cleaned_title == existing.get("title", "")
        ):
            return True, "Saved."
        chats[chat_key] = {
            "mode": normalized,
            "title": cleaned_title or existing.get("title", ""),
            "updated_at": _now(),
        }
        written = await db_client.settings_document_write(
            DOCUMENT_KEY, _render_document(updated)
        )
        if not written:
            return False, "The settings store refused the write; nothing changed."
        _cache = updated
        _loaded = True
    logger.info("AI_CHAT_MODE chat=%s override=%s", chat_key, normalized)
    return True, "Saved."


async def clear_chat_mode(chat_id: Any) -> tuple[bool, str]:
    return await set_chat_mode(chat_id, MODE_INHERIT)


def list_configured_chats() -> list[dict[str, Any]]:
    """Every chat that currently has an override (no fixed count limit)."""
    entries: list[dict[str, Any]] = []
    for raw_chat_id, entry in _cache.get("chats", {}).items():
        if not isinstance(entry, dict):
            continue
        mode = entry.get("mode")
        if mode not in MODES:
            continue
        try:
            chat_id = int(raw_chat_id)
        except (TypeError, ValueError):
            continue
        entries.append({
            "chat_id": chat_id,
            "mode": mode,
            "mode_label": mode_label(mode),
            "title": str(entry.get("title") or ""),
            "updated_at": str(entry.get("updated_at") or ""),
        })
    entries.sort(key=lambda item: (item["title"].casefold(), item["chat_id"]))
    return entries


def chat_title(chat_id: Any) -> str:
    if not _valid_chat_id(chat_id):
        return ""
    entry = _cache.get("chats", {}).get(str(int(chat_id)))
    if isinstance(entry, dict):
        return str(entry.get("title") or "")
    return ""
