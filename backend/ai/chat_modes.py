"""Automatic per-chat AI delivery mode resolution.

Only two delivery modes exist:

  ``edit``    — Default/Edit: the existing standard edit-in-place delivery.
  ``replace`` — Replace: the existing Helper Bot inline query/menu flow.

The effective mode for a chat is selected automatically from that chat's real
Telegram auto-delete timer:

  * any active timer (any positive period, no threshold) → ``edit``
  * disabled timer (no value / zero) → ``replace``
  * unknown state or detection failure → ``edit`` (safe fallback)

Resolutions are cached per chat in this process (bounded) and the underlying
Telegram timer lookup has its own bounded TTL cache. No database migration is
introduced. The legacy ``ai_chat_interaction_mode:v1`` document is only read
for backward compatibility: obsolete mode values (for example ``hybrid``) are
ignored safely, existing user data is preserved untouched, and no write is
made to it.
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
MODES: tuple[str, ...] = (MODE_EDIT, MODE_REPLACE)
#: Old saved values that are no longer executable modes. They are tolerated on
#: read and resolve to the safe fallback instead of crashing or being selected.
OBSOLETE_MODES: frozenset[str] = frozenset({"hybrid"})

SHORT_LABELS: dict[str, str] = {
    MODE_EDIT: "Default/Edit",
    MODE_REPLACE: "Replace",
}

LONG_LABELS: dict[str, str] = {
    MODE_EDIT: "Default/Edit",
    MODE_REPLACE: "Replace / Helper Panel",
}

TIMER_ACTIVE = "active"
TIMER_DISABLED = "disabled"
TIMER_UNKNOWN = "unknown"

DEFAULTS: dict[str, Any] = {"default": MODE_EDIT}
MAX_TITLE_CHARS = 160
MAX_RESOLUTIONS = 512

_lock = asyncio.Lock()
_loaded = False
_readable = False
_cache: dict[str, Any] = {"default": MODE_EDIT, "chats": {}}
_resolutions: dict[str, dict[str, Any]] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def mode_label(mode: Any, *, long: bool = False) -> str:
    key = str(mode or "").strip().lower()
    table = LONG_LABELS if long else SHORT_LABELS
    return table.get(key, "Default/Edit")


def normalize_mode(value: Any) -> str:
    """Return an executable mode, or ``""`` for unknown/obsolete values."""
    key = str(value or "").strip().lower()
    return key if key in MODES else ""


def is_obsolete_mode(value: Any) -> bool:
    return str(value or "").strip().lower() in OBSOLETE_MODES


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
    """Read one legacy document safely; obsolete/invalid entries are ignored.

    ``edit``/``replace`` remain parseable for compatibility, but the effective
    mode never reads this snapshot for selection — the chat timer is
    authoritative.
    """
    if not isinstance(document, str) or not document.strip():
        return _empty_cache()
    try:
        payload = json.loads(document)
    except (TypeError, ValueError):
        return _empty_cache()
    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        return _empty_cache()
    default = normalize_mode(payload.get("default")) or MODE_EDIT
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


async def _load_locked() -> None:
    global _loaded, _readable, _cache
    try:
        raw, readable = await db_client.settings_document_state(DOCUMENT_KEY)
    except Exception as exc:  # noqa: BLE001 — unreadable stays fail-safe
        logger.warning("[AI_CHAT_MODE] legacy document read failed: %s", type(exc).__name__)
        raw, readable = None, False
    _cache = _parse(raw) if readable else _empty_cache()
    _readable = bool(readable)
    _loaded = True
    logger.info(
        "AI_CHAT_MODE legacy document loaded readable=%s legacy_default=%s legacy_chats=%d",
        _readable, _cache["default"], len(_cache["chats"]),
    )


async def load() -> dict[str, Any]:
    """Read the legacy mode document safely (no writes, no selection effect)."""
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
    _resolutions.clear()


def mode_for_timer(timer_state: Any) -> str:
    """Map the three timer states to a delivery mode.

    Any active timer means Default/Edit regardless of duration. A disabled
    timer means Replace. Unknown (or any unexpected value) safely means
    Default/Edit.
    """
    state = str(timer_state or "").strip().lower()
    if state == TIMER_DISABLED:
        return MODE_REPLACE
    if state == TIMER_ACTIVE:
        return MODE_EDIT
    return MODE_EDIT


def timer_state_label(timer_state: Any, timer_period: Any = None) -> str:
    state = str(timer_state or "").strip().lower()
    if state == TIMER_ACTIVE:
        if isinstance(timer_period, int) and not isinstance(timer_period, bool) and timer_period > 0:
            return f"Active ({timer_period}s)"
        return "Active"
    if state == TIMER_DISABLED:
        return "Disabled"
    return "Unknown"


def _snapshot(mode: str, state: str, period: int | None) -> dict[str, Any]:
    return {
        "mode": mode,
        "source": "auto_timer" if state in (TIMER_ACTIVE, TIMER_DISABLED) else "auto_fallback",
        "timer_state": state,
        "timer_period": period,
        "default": MODE_EDIT,
        "override": "",
    }


def _remember_resolution(chat_id: Any, snapshot: dict[str, Any]) -> None:
    if not _valid_chat_id(chat_id):
        return
    key = str(int(chat_id))
    _resolutions.pop(key, None)
    _resolutions[key] = deepcopy(snapshot)
    while len(_resolutions) > MAX_RESOLUTIONS:
        _resolutions.pop(next(iter(_resolutions)))


async def resolve_mode(
    chat_id: Any,
    *,
    client: Any = None,
    timer_state: Any = None,
    timer_period: Any = None,
    peer: Any = None,
) -> dict[str, Any]:
    """Resolve the effective mode for one chat from its auto-delete timer.

    Never raises. A missing client or any detection failure resolves to
    UNKNOWN and therefore to the safe Default/Edit fallback.
    """
    state = TIMER_UNKNOWN
    period: int | None = None
    if timer_state is not None:
        raw_state = str(timer_state or "").strip().lower()
        if raw_state in (TIMER_ACTIVE, TIMER_DISABLED, TIMER_UNKNOWN):
            state = raw_state
        if (
            isinstance(timer_period, int)
            and not isinstance(timer_period, bool)
            and timer_period >= 0
        ):
            period = timer_period
    else:
        try:
            from backend.telegram_api import auto_delete

            active_client = client
            if active_client is None:
                try:
                    from backend.helper import inline_engine
                    active_client = inline_engine.get_self_client()
                except Exception:
                    active_client = None
            info = await auto_delete.get_chat_auto_delete(
                active_client, chat_id, peer=peer,
            )
            state = info.state
            period = info.period
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — detection never breaks AI
            logger.warning(
                "[AI_CHAT_MODE] timer resolution failed: %s", type(exc).__name__,
            )
            state, period = TIMER_UNKNOWN, None
    mode = mode_for_timer(state)
    snapshot = _snapshot(mode, state, period)
    _remember_resolution(chat_id, snapshot)
    return snapshot


def resolve_cached(chat_id: Any) -> dict[str, Any]:
    """Return the last resolution for this chat, else the safe fallback."""
    if _valid_chat_id(chat_id):
        snapshot = _resolutions.get(str(int(chat_id)))
        if isinstance(snapshot, dict):
            return deepcopy(snapshot)
    return _snapshot(MODE_EDIT, TIMER_UNKNOWN, None)
