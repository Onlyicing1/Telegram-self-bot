"""Telegram chat auto-delete timer lookup for AI delivery mode selection.

Returns only the three pieces of information the interaction-mode resolver
needs: whether the chat has an ACTIVE timer (any positive period), whether the
timer is DISABLED (no value or zero), or UNKNOWN when Telegram cannot be read
reliably. There is deliberately no duration threshold or maximum timer limit.

The lookup is cached per chat with a short TTL and single-flight locking so
one chat never issues repeated RPCs for concurrent/rapid AI requests. The
request is bounded and never raises: any failure resolves to UNKNOWN.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Any

from telethon import functions, types
from telethon import utils as tl_utils

from backend.runtime.operation_watchdog import guarded_await

logger = logging.getLogger(__name__)

TIMER_ACTIVE = "active"
TIMER_DISABLED = "disabled"
TIMER_UNKNOWN = "unknown"

CACHE_TTL_S = 60.0
UNKNOWN_CACHE_TTL_S = 10.0
MAX_CACHE_ENTRIES = 512
RPC_TIMEOUT_S = 5.0

_cache: dict[int, tuple["AutoDeleteInfo", float]] = {}
_locks: dict[int, asyncio.Lock] = {}


@dataclass(frozen=True)
class AutoDeleteInfo:
    state: str = TIMER_UNKNOWN
    period: int | None = None


def classify_auto_delete_period(period: Any) -> AutoDeleteInfo:
    """Classify Telegram's ``ttl_period`` value with no duration threshold."""
    if period is None:
        return AutoDeleteInfo(TIMER_DISABLED, 0)
    if isinstance(period, bool) or not isinstance(period, int):
        return AutoDeleteInfo(TIMER_UNKNOWN, None)
    if period < 0:
        return AutoDeleteInfo(TIMER_UNKNOWN, None)
    if period == 0:
        return AutoDeleteInfo(TIMER_DISABLED, 0)
    return AutoDeleteInfo(TIMER_ACTIVE, period)


def reset_cache_for_tests() -> None:
    _cache.clear()
    _locks.clear()


def _chat_key(chat_id: Any) -> int | None:
    if isinstance(chat_id, bool):
        return None
    try:
        value = int(chat_id)
    except (TypeError, ValueError):
        return None
    return value or None


def _prune(now: float) -> None:
    expired = [key for key, (_info, expires) in _cache.items() if expires <= now]
    for key in expired:
        _cache.pop(key, None)
    while len(_cache) > MAX_CACHE_ENTRIES:
        _cache.pop(next(iter(_cache)))
    if len(_locks) > MAX_CACHE_ENTRIES:
        for key in list(_locks):
            if key not in _cache:
                _locks.pop(key, None)


def _normalize_input_peer(peer: Any) -> Any | None:
    if peer is None:
        return None
    try:
        return tl_utils.get_input_peer(peer)
    except Exception:
        return None


def _matching_dialog(result: Any, chat_id: int) -> tuple[bool, Any]:
    dialogs = getattr(result, "dialogs", None)
    if not isinstance(dialogs, (list, tuple)):
        return False, None
    for dialog in dialogs:
        peer = getattr(dialog, "peer", None)
        if peer is None:
            continue
        matched = False
        try:
            matched = tl_utils.get_peer_id(peer) == chat_id
        except Exception:
            matched = False
        if not matched:
            for attr in ("channel_id", "chat_id", "user_id"):
                raw = getattr(peer, attr, None)
                if raw and str(raw) == str(abs(chat_id)):
                    matched = True
                    break
        if matched:
            return True, dialog
    return False, None


async def _fetch(
    client: Any, chat_id: int, peer: Any = None,
) -> AutoDeleteInfo:
    input_peer = _normalize_input_peer(peer)
    if input_peer is None:
        if not hasattr(client, "get_input_entity"):
            return AutoDeleteInfo(TIMER_UNKNOWN)
        try:
            entity = await guarded_await(
                client.get_input_entity(chat_id),
                name="telegram:auto_delete:peer",
                timeout=RPC_TIMEOUT_S,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — detection is best effort
            logger.debug("auto_delete peer resolve failed: %s", type(exc).__name__)
            return AutoDeleteInfo(TIMER_UNKNOWN)
        input_peer = _normalize_input_peer(entity)
    if input_peer is None:
        return AutoDeleteInfo(TIMER_UNKNOWN)
    request = functions.messages.GetPeerDialogsRequest(
        peers=[types.InputDialogPeer(peer=input_peer)],
    )
    try:
        result = await guarded_await(
            client(request),
            name="telegram:auto_delete:dialogs",
            timeout=RPC_TIMEOUT_S,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — detection is best effort
        logger.info("auto_delete lookup failed: %s", type(exc).__name__)
        return AutoDeleteInfo(TIMER_UNKNOWN)
    found, dialog = _matching_dialog(result, chat_id)
    if not found or dialog is None:
        return AutoDeleteInfo(TIMER_UNKNOWN)
    if not hasattr(dialog, "ttl_period"):
        return AutoDeleteInfo(TIMER_UNKNOWN)
    return classify_auto_delete_period(getattr(dialog, "ttl_period", None))


async def get_chat_auto_delete(
    client: Any, chat_id: Any, *, peer: Any = None,
) -> AutoDeleteInfo:
    """Return the chat's real auto-delete timer state (cached, bounded)."""
    key = _chat_key(chat_id)
    if key is None or client is None:
        return AutoDeleteInfo(TIMER_UNKNOWN)
    now = time.monotonic()
    cached = _cache.get(key)
    if cached is not None and cached[1] > now:
        return cached[0]
    lock = _locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _locks[key] = lock
    async with lock:
        now = time.monotonic()
        cached = _cache.get(key)
        if cached is not None and cached[1] > now:
            return cached[0]
        info = await _fetch(client, key, peer)
        ttl = UNKNOWN_CACHE_TTL_S if info.state == TIMER_UNKNOWN else CACHE_TTL_S
        _cache[key] = (info, now + ttl)
        _prune(now)
        logger.info(
            "AUTO_DELETE_TIMER chat=%s state=%s period=%s",
            key, info.state, info.period if info.period is not None else "-",
        )
        return info
