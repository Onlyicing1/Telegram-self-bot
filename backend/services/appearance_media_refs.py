"""Appearance preview video state — two deliberately separate records.

The preview video has these identities, which must never be conflated:

1. **Self-Bot selection** (:class:`SelectionState`) — the persisted
   ``panel_settings`` object key plus an in-memory revision. Self owns it,
   restores it once at startup from the settings cache, updates RAM
   immediately on a selection change, and persists changes serialized with
   newest-write-wins.
2. **Panel message identity** (:class:`PanelDelivery`) — which ``(chat, msg)``
   received which delivery mode/selection, so a main-page panel can be reused
   or replaced without guessing from text.

The media itself is delivered by public, versioned Render HTTP URLs built by
``appearance_service`` and fetched by Telegram directly. This module stores no
Telegram document reference, no Telegram file/message id, and never uploads,
sends or forwards media. Self-Bot does not edit the Helper-owned panel.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from backend.services import settings_service

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SelectionState:
    """Self-Bot's in-memory authoritative selection."""

    key: str
    revision: int


@dataclass(frozen=True)
class PanelDelivery:
    """Which delivery one panel message actually carries."""

    mode: str                 # "video" | "text" | "failed"
    selection_key: str
    panel_id: str = ""
    extra: str = ""


# ── 1. Self-Bot selection state ──────────────────────────────────────────────

_selection = SelectionState(key="", revision=0)
_selection_loaded = False
_write_lock = asyncio.Lock()
_last_persisted_key: str | None = None


def restore_selection_at_startup() -> str:
    """Load the persisted selection from the existing settings cache ONCE.

    Called by RuntimeSupervisor right after ``settings_service.load_all()``.
    This performs no database read of its own: it reads the already-loaded
    in-memory settings cache.
    """
    global _selection, _selection_loaded, _last_persisted_key
    key = settings_service.appearance_preview_image_key()
    if not isinstance(key, str):
        key = ""
    _selection = SelectionState(key=key, revision=_selection.revision + 1)
    _selection_loaded = True
    _last_persisted_key = key
    logger.info("[APPEARANCE] selection restored to RAM: stored=%s", bool(key))
    return key


def _ensure_selection_loaded() -> SelectionState:
    if not _selection_loaded:
        restore_selection_at_startup()
    return _selection


def current_selection() -> SelectionState:
    """The current authoritative Self-Bot selection (RAM only)."""
    return _ensure_selection_loaded()


def current_selection_key() -> str:
    return current_selection().key


def selection_revision() -> int:
    return current_selection().revision


async def select_media(key: str) -> bool:
    """Update RAM immediately, then persist with newest-write-wins ordering.

    The RAM update happens BEFORE any ``await``, so every panel request that
    starts afterwards observes the new key. Writes are serialized; an older
    operation that is superseded before it writes is skipped, and an older
    in-flight write is followed by the newest value before the lock is released.
    """
    global _selection, _selection_loaded, _last_persisted_key

    new_key = "" if key is None else str(key)
    if "\x00" in new_key or len(new_key) > 256:
        return False
    _ensure_selection_loaded()
    old_selection = _selection
    if old_selection.key == new_key:
        return True

    _selection = SelectionState(key=new_key, revision=_selection.revision + 1)
    _selection_loaded = True
    new_revision = _selection.revision
    clear_last_failure()

    # Yield once after the RAM update: concurrent selection changes both become
    # visible immediately, and the persistence check below serializes only the
    # newest revision (older waiters observe the revision mismatch and stop).
    await asyncio.sleep(0)

    async with _write_lock:
        # A newer select_media() already replaced RAM while this task waited.
        if _selection.revision != new_revision:
            return True
        if _last_persisted_key == new_key:
            return True
        ok = settings_service.set_appearance_preview_image_key(new_key)
        if not ok:
            if _selection.revision == new_revision:
                _selection = SelectionState(
                    key=old_selection.key, revision=_selection.revision + 1,
                )
            return False
        _last_persisted_key = new_key

        # If a newer selection arrived while the DB write was in flight, persist
        # that newest value before releasing the serialization lock, so the
        # final durable row can never be left on the older key.
        while _selection.key != new_key:
            latest_key = _selection.key
            latest_revision = _selection.revision
            latest_ok = settings_service.set_appearance_preview_image_key(
                latest_key
            )
            if not latest_ok:
                if _selection.revision == latest_revision:
                    _selection = SelectionState(
                        key=old_selection.key,
                        revision=_selection.revision + 1,
                    )
                return False
            _last_persisted_key = latest_key
            if _selection.key == latest_key:
                break
            new_key = latest_key
        return True


# ── 2. Explicit delivery failure state ───────────────────────────────────────

_last_failure: dict[str, str] = {}


def note_failure(reason: str, selection_key: str = "") -> None:
    _last_failure.clear()
    _last_failure["reason"] = str(reason or "video delivery failed")
    _last_failure["selection_key"] = str(selection_key or "")


def clear_last_failure() -> None:
    _last_failure.clear()


def last_failure() -> dict[str, str]:
    return dict(_last_failure)


# ── 3. Panel message delivery identity ───────────────────────────────────────

_panel_deliveries: dict[tuple[int, int], PanelDelivery] = {}


def record_panel_delivery(
    chat_id: int,
    msg_id: int,
    mode: str,
    selection_key: str = "",
    *,
    panel_id: str = "",
    extra: str = "",
) -> None:
    if not chat_id or not msg_id:
        return
    _panel_deliveries[(int(chat_id), int(msg_id))] = PanelDelivery(
        mode=str(mode or "text"),
        selection_key=str(selection_key or ""),
        panel_id=str(panel_id or ""),
        extra=str(extra or ""),
    )


def get_panel_delivery(chat_id: int, msg_id: int) -> PanelDelivery | None:
    if not chat_id or not msg_id:
        return None
    return _panel_deliveries.get((int(chat_id), int(msg_id)))


def forget_panel_delivery(chat_id: int, msg_id: int) -> None:
    _panel_deliveries.pop((int(chat_id or 0), int(msg_id or 0)), None)


def reset_for_tests() -> None:
    """Clear every process-local state; used only by isolated tests."""
    global _selection, _selection_loaded, _last_persisted_key
    _selection = SelectionState(key="", revision=0)
    _selection_loaded = False
    _last_persisted_key = None
    _last_failure.clear()
    _panel_deliveries.clear()
