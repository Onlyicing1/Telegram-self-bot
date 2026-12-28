"""Durable Helper-Bot reference for the selected Appearance preview video.

The Helper Bot obtains its own ``InputDocument`` through a direct
``messages.uploadMedia`` upload (no chat message is created anywhere). This
module persists only that Helper-owned reference in the existing
``bot_settings`` JSON document store (no schema change), so a restart can reuse
it without uploading again. An expired or refused reference is dropped and
refreshed through the same direct upload path.

No Saved Messages message, forward, relay or owner-client document is stored
or used here: a Telegram document reference belongs to the client that obtained
it, and the Helper Bot is the only client that uploads and uses this media.
"""
from __future__ import annotations

import base64
import json
import logging
from datetime import datetime, timezone
from typing import Any

from telethon.tl import types

from backend.db import client as db_client

logger = logging.getLogger(__name__)

DOCUMENT_KEY = "appearance_media_refs:v1"
DOCUMENT_VERSION = 2

_state: dict[str, Any] | None = None
_loaded = False
_revision = 0


def reset_state() -> None:
    """Forget process-local state (isolated tests and process start)."""
    global _state, _loaded, _revision
    _state = None
    _loaded = False
    _revision += 1


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _encode_ref(obj: Any) -> dict[str, Any] | None:
    if obj is None:
        return None
    try:
        object_id = int(getattr(obj, "id", 0) or 0)
        access_hash = int(getattr(obj, "access_hash", 0) or 0)
    except (TypeError, ValueError):
        return None
    if not object_id or not access_hash:
        return None
    raw = getattr(obj, "file_reference", b"") or b""
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    try:
        encoded = base64.b64encode(bytes(raw)).decode("ascii")
    except (TypeError, ValueError):
        return None
    payload: dict[str, Any] = {
        "id": object_id,
        "access_hash": access_hash,
        "file_reference": encoded,
    }
    dc_id = getattr(obj, "dc_id", None)
    if dc_id:
        try:
            payload["dc_id"] = int(dc_id)
        except (TypeError, ValueError):
            pass
    return payload


def ref_from_object(obj: Any) -> dict[str, Any] | None:
    return _encode_ref(obj)


def _clean_ref(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    try:
        object_id = int(raw.get("id", 0) or 0)
        access_hash = int(raw.get("access_hash", 0) or 0)
    except (TypeError, ValueError):
        return None
    if not object_id or not access_hash:
        return None
    clean: dict[str, Any] = {
        "id": object_id,
        "access_hash": access_hash,
        "file_reference": str(raw.get("file_reference", "") or ""),
    }
    if raw.get("dc_id") is not None:
        try:
            clean["dc_id"] = int(raw["dc_id"])
        except (TypeError, ValueError):
            pass
    return clean


def _ref_bytes(raw: dict[str, Any]) -> bytes:
    try:
        return base64.b64decode(str(raw.get("file_reference", "")).encode("ascii"))
    except Exception:  # noqa: BLE001 — malformed persisted data is invalid
        return b""


def input_document(raw: dict[str, Any] | None) -> types.InputDocument | None:
    ref = _clean_ref(raw)
    if ref is None:
        return None
    return types.InputDocument(
        id=ref["id"],
        access_hash=ref["access_hash"],
        file_reference=_ref_bytes(ref),
    )


def _clean_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    version = str(raw.get("version", "") or "").strip()
    key = str(raw.get("key", "") or "").strip()
    if not version or not key:
        return None
    # New shape stores the Helper reference directly. The previous shape kept
    # it under ``helper.ref``; that same Helper reference is still valid and is
    # read without touching any other field (any old Saved Messages id is
    # ignored and never used).
    ref = _clean_ref(raw.get("ref"))
    if ref is None:
        helper = raw.get("helper")
        if isinstance(helper, dict):
            ref = _clean_ref(helper.get("ref"))
    if ref is None:
        return None
    return {
        "version": version,
        "key": key,
        "kind": "video",
        "ref": ref,
        "updated_at": str(raw.get("updated_at", "") or ""),
    }


async def load(*, force: bool = False) -> dict[str, Any] | None:
    """Read the durable Helper reference once; a failed read keeps the cache."""
    global _state, _loaded, _revision
    if _loaded and not force:
        return _state
    try:
        raw, readable = await db_client.settings_document_state(DOCUMENT_KEY)
    except Exception as exc:  # noqa: BLE001 — a read failure is not "no media"
        logger.warning("[APPEARANCE] media reference read failed: %s", exc)
        raw, readable = None, False
    if not readable:
        return _state
    entry = None
    if raw:
        try:
            document = json.loads(raw)
            if (
                isinstance(document, dict)
                and int(document.get("version", 0)) in (1, DOCUMENT_VERSION)
            ):
                entry = _clean_entry(document.get("video"))
        except Exception as exc:  # noqa: BLE001 — malformed data is invalid
            logger.warning("[APPEARANCE] media reference document malformed: %s", exc)
    _state = entry
    _loaded = True
    _revision += 1
    return _state


def current() -> dict[str, Any] | None:
    return _state


def entry_for(version: str, key: str) -> dict[str, Any] | None:
    state = _state
    if not state:
        return None
    if state.get("version") != version or state.get("key") != key:
        return None
    return state


def ref_for(version: str, key: str) -> dict[str, Any] | None:
    entry = entry_for(version, key)
    if not entry:
        return None
    ref = entry.get("ref")
    return ref if isinstance(ref, dict) else None


def document_for(version: str, key: str) -> types.InputDocument | None:
    return input_document(ref_for(version, key))


def _document(entry: dict[str, Any] | None) -> str:
    return json.dumps(
        {"version": DOCUMENT_VERSION, "video": entry},
        ensure_ascii=False,
        separators=(",", ":"),
    )


async def _persist(entry: dict[str, Any] | None) -> bool:
    try:
        return bool(
            await db_client.settings_document_write(DOCUMENT_KEY, _document(entry))
        )
    except Exception as exc:  # noqa: BLE001 — a failed write is reported honestly
        logger.warning("[APPEARANCE] media reference write failed: %s", exc)
        return False


async def _persist_current(expected_revision: int | None = None) -> bool:
    """Write the newest in-memory state; a stale writer never wins last.

    Invalidation is synchronous (inside a callback/inline path), so its
    persistence is scheduled. A repair can store a fresh Helper reference
    before that scheduled write runs. Every writer therefore re-checks the
    revision after its write and, when superseded, writes the newest state so
    an old snapshot can never replace a newer reference on disk.
    """
    global _revision
    while True:
        if expected_revision is not None and expected_revision != _revision:
            return True
        entry = _state
        revision = _revision
        ok = await _persist(entry)
        if revision == _revision:
            return ok
        expected_revision = None


async def store(version: str, key: str, *, ref: dict[str, Any]) -> bool:
    """Persist the Helper Bot's direct-upload document reference."""
    global _state, _revision
    clean = _clean_ref(ref)
    if not version or not key or clean is None:
        return False
    _state = {
        "version": version,
        "key": key,
        "kind": "video",
        "ref": clean,
        "updated_at": _now(),
    }
    _revision += 1
    return await _persist_current()


def _clear_in_memory(
    version: str = "", key: str = "",
) -> tuple[bool, int | None]:
    global _state, _revision
    if not _state:
        return False, None
    if version and _state.get("version") != version:
        return False, None
    if key and _state.get("key") != key:
        return False, None
    _state = None
    _revision += 1
    return True, _revision


async def clear(version: str = "", key: str = "") -> bool:
    changed, revision = _clear_in_memory(version, key)
    if not changed:
        return False
    return await _persist_current(revision)


def clear_now(version: str = "", key: str = "") -> None:
    """Invalidate a stale reference immediately; persistence is best-effort."""
    changed, revision = _clear_in_memory(version, key)
    if not changed:
        return
    try:
        import asyncio

        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_persist_current(revision))
    task.add_done_callback(lambda t: t.cancelled() or t.exception())
