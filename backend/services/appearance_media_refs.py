"""Durable Telegram references for the selected Appearance preview video.

Selection/update is the only place that uploads media to Telegram. It saves
one copy to Saved Messages, prepares the Helper Bot's own reference once, and
stores both in the existing ``bot_settings`` JSON document store (no schema
change). Menu reuses the persisted Helper reference and never downloads,
uploads, forwards or relays media inside the inline-query window.

Telegram file references are scoped to the client that obtained them. The
Self client's Saved Messages reference is kept separate from the Helper Bot's
document reference used by inline results.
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
DOCUMENT_VERSION = 1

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
    entry: dict[str, Any] = {
        "version": version,
        "key": key,
        "kind": "video",
        "updated_at": str(raw.get("updated_at", "") or ""),
    }
    saved = raw.get("saved")
    if isinstance(saved, dict):
        ref = _clean_ref(saved.get("ref"))
        try:
            chat_id = int(saved.get("chat_id", 0) or 0)
            msg_id = int(saved.get("msg_id", 0) or 0)
        except (TypeError, ValueError):
            chat_id = msg_id = 0
        if ref is not None and chat_id and msg_id:
            entry["saved"] = {
                "chat_id": chat_id,
                "msg_id": msg_id,
                "ref": ref,
            }
    helper = raw.get("helper")
    if isinstance(helper, dict):
        ref = _clean_ref(helper.get("ref"))
        if ref is not None:
            entry["helper"] = {
                "ref": ref,
                "method": str(helper.get("method", "") or ""),
            }
    if "saved" not in entry and "helper" not in entry:
        return None
    return entry


async def load(*, force: bool = False) -> dict[str, Any] | None:
    """Read the durable references once; a failed read keeps the live cache."""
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
                and int(document.get("version", 0)) == DOCUMENT_VERSION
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


def saved_for(version: str, key: str) -> dict[str, Any] | None:
    entry = entry_for(version, key)
    saved = entry.get("saved") if entry else None
    return saved if isinstance(saved, dict) else None


def helper_ref_for(version: str, key: str) -> dict[str, Any] | None:
    entry = entry_for(version, key)
    helper = entry.get("helper") if entry else None
    return helper if isinstance(helper, dict) and helper.get("ref") else None


def helper_document_for(version: str, key: str) -> types.InputDocument | None:
    helper = helper_ref_for(version, key)
    if not helper:
        return None
    return input_document(helper.get("ref"))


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

    Telegram invalidation is synchronous (inside a callback/inline path), so
    its persistence is scheduled. A repair can store a fresh Helper reference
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


async def store_saved(
    version: str,
    key: str,
    *,
    chat_id: int,
    msg_id: int,
    ref: dict[str, Any],
) -> bool:
    global _state, _revision
    clean = _clean_ref(ref)
    if not version or not key or clean is None or not chat_id or not msg_id:
        return False
    _state = {
        "version": version,
        "key": key,
        "kind": "video",
        "saved": {
            "chat_id": int(chat_id),
            "msg_id": int(msg_id),
            "ref": clean,
        },
        "updated_at": _now(),
    }
    _revision += 1
    return await _persist_current()


async def store_helper(
    version: str,
    key: str,
    *,
    ref: dict[str, Any],
    method: str = "",
) -> bool:
    global _state, _revision
    clean = _clean_ref(ref)
    if not version or not key or clean is None:
        return False
    state = entry_for(version, key)
    if state is None:
        state = {
            "version": version,
            "key": key,
            "kind": "video",
            "updated_at": _now(),
        }
    state = dict(state)
    state["helper"] = {"ref": clean, "method": str(method or "")}
    state["updated_at"] = _now()
    _state = state
    _revision += 1
    return await _persist_current()


def _drop_helper(version: str, key: str) -> tuple[bool, int | None]:
    global _state, _revision
    entry = entry_for(version, key)
    if entry is None or "helper" not in entry:
        return False, None
    updated = {k: v for k, v in entry.items() if k != "helper"}
    updated["updated_at"] = _now()
    _state = None if "saved" not in updated else updated
    _revision += 1
    return True, _revision


async def forget_helper(version: str, key: str) -> bool:
    changed, revision = _drop_helper(version, key)
    if not changed:
        return False
    return await _persist_current(revision)


def _schedule_persist(revision: int) -> None:
    try:
        import asyncio

        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_persist_current(revision))
    task.add_done_callback(lambda t: t.cancelled() or t.exception())


def forget_helper_now(version: str, key: str) -> None:
    """Drop a refused Helper reference immediately and persist best-effort."""
    changed, revision = _drop_helper(version, key)
    if not changed:
        return
    _schedule_persist(revision)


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
    """Invalidate stale references immediately; persistence is best-effort."""
    changed, revision = _clear_in_memory(version, key)
    if not changed:
        return
    _schedule_persist(revision)
