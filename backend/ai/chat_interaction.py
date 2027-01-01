"""Per-chat AI interaction request registry and Helper-Bot delivery.

The request registry is persisted in ONE bounded JSON document in the
existing durable ``bot_settings`` store (no new table/column/migration). A
request is registered BEFORE its original message can be removed. The
original message is removed only after the Helper Bot owns a delivered
placeholder message containing the request, so the original prompt survives
a Helper-Bot failure.

Callback data is always tied to the request id and validated against the
actual click chat. Record lookups and field updates are atomic under one
lock, and terminal actions are idempotent.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from backend.ai import chat_modes
from backend.ai.tools import delivery as delivery_mod
from backend.db import client as db_client
from backend.helper import symbols as sym

logger = logging.getLogger(__name__)

_MAX_TRACE_FRAMES = 12


def _sanitized_traceback(exc: BaseException) -> str:
    """Frames and exception types only: never messages, locals or secrets."""
    chain: list[str] = []
    frames: list[str] = []
    current: BaseException | None = exc
    while current is not None and len(chain) < 4:
        chain.append(type(current).__name__)
        tb = current.__traceback__
        while tb is not None and len(frames) < _MAX_TRACE_FRAMES:
            code = tb.tb_frame.f_code
            filename = os.path.basename(str(code.co_filename or "?"))
            frames.append(f"{filename}:{tb.tb_lineno}:{code.co_name}")
            tb = tb.tb_next
        next_exc = current.__cause__ if current.__cause__ is not None else current.__context__
        if next_exc is current:
            break
        current = next_exc
    trace = " <- ".join(frames) or "no_frames"
    return f"{','.join(chain)}@{trace}"


def _rpc_error_fields(exc: BaseException) -> dict[str, Any]:
    """Telegram's own code/error for an RPCError; fixed server text only."""
    try:
        from telethon.errors import RPCError
    except Exception:
        return {}
    if not isinstance(exc, RPCError):
        return {}
    code = getattr(exc, "code", 0)
    message = " ".join(str(getattr(exc, "message", "") or "").split())[:120]
    return {"rpc_code": code, "rpc_error": message}


def _log_stage_failure(
    request_id: str, stage: str, exc: BaseException, **fields: Any,
) -> None:
    merged = dict(_rpc_error_fields(exc))
    merged.update(fields)
    extra = " ".join(
        f"{key}={value}" for key, value in merged.items()
        if value not in (None, "")
    )
    logger.warning(
        "[AI_INTERACTION] request=%s stage=%s failed exc=%s trace=%s%s",
        request_id or "-", stage, type(exc).__name__,
        _sanitized_traceback(exc), (" " + extra) if extra else "",
    )


DOCUMENT_KEY = "ai_chat_interaction_requests:v1"
SCHEMA_VERSION = 1

#: Legacy cap retained for compatibility; active requests are never dropped.
MAX_REQUESTS = 100
#: Terminal retention policy: at most ten recent failure summaries and only
#: the latest completed interaction (so its visible response controls work).
#: Closed records are deleted immediately.
MAX_FAILURE_SUMMARIES = 10
MAX_RETAINED_COMPLETED = 1
MAX_FAILURE_SUMMARY_BYTES = 4096
FAILURE_PROMPT_LIMIT = 512
FAILURE_RESPONSE_LIMIT = 2048
FAILURE_COMPANION_LIMIT = 512
FAILURE_MAX_SOURCES = 4
_CLOSED_TOMBSTONE_LIMIT = 32
_ACTIVE_STATUSES = frozenset({
    "registered",
    "edit_ready",
    "helper_sent",
    "running",
    "delivering",
})
PROMPT_LIMIT = 4096
MAX_RESPONSE_CHARS = 50000
MAX_SOURCES = 16
MAX_HELPER_MESSAGES = 8
HELPER_RPC_TIMEOUT_S = 15.0
#: How long to wait for Telegram's updateBotInlineSend.msg_id after the inline
#: result was sent. Without it the Helper Bot has no handle to edit the message.
INLINE_ID_WAIT_S = 8.0

#: One Telegram message may not exceed 4096 UTF-16 units; the shared delivery
#: renderer reserves a safe margin (SAFE_LIMIT) including the provenance mark.
SINGLE_MESSAGE_LIMIT = delivery_mod.SAFE_LIMIT
QUESTION_LAYOUT_MAX_UNITS = 1800
SUMMARIZER_TIMEOUT_S = 25.0

_REQUEST_ID_RE = re.compile(r"^[0-9a-f]{10}$")

_lock = asyncio.Lock()
_loaded = False
_readable = False
_cache: dict[str, dict[str, Any]] = {}
_pending_requests: dict[str, dict[str, Any]] = {}
_closed_tombstones: dict[str, dict[str, Any]] = {}
_followups_inflight: set[str] = set()
_followup_tasks: dict[str, asyncio.Task] = {}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _valid_request_id(request_id: Any) -> bool:
    return isinstance(request_id, str) and bool(_REQUEST_ID_RE.fullmatch(request_id))


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _owner_id() -> int:
    try:
        from backend.helper.inline_engine import get_owner_id
        return _safe_int(get_owner_id())
    except Exception:
        return 0


def _record_allowed(
    record: dict[str, Any], chat_id: int, message_id: int = 0,
) -> bool:
    # Callbacks belong to the Helper-owned message, not the user's original.
    expected_chat = (
        _safe_int(record.get("helper_chat_id"))
        or _safe_int(record.get("chat_id"))
    )
    if expected_chat != _safe_int(chat_id):
        return False
    owner = _owner_id()
    record_owner = _safe_int(record.get("owner_id"))
    if owner and record_owner and owner != record_owner:
        return False
    target = _safe_int(message_id)
    if target <= 0:
        return False
    if target == _safe_int(record.get("message_id")):
        return False
    final_id = _safe_int(record.get("final_message_id"))
    if final_id > 0:
        if target != final_id:
            return False
    else:
        helper_ids = [_safe_int(item) for item in (record.get("helper_message_ids") or [])]
        if target not in helper_ids:
            return False
    return True


def _bounded_text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.replace("\x00", "")[:limit]


def _valid_source_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    url = value.strip()
    if not url or len(url) > 2048 or any(ch.isspace() for ch in url):
        return ""
    try:
        parsed = urlsplit(url)
    except Exception:
        return ""
    if parsed.scheme.lower() not in ("http", "https"):
        return ""
    if not parsed.hostname or parsed.username or parsed.password:
        return ""
    return url


def _normalize_inline_message_id(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return ""
    try:
        from backend.helper import inline_engine
        if inline_engine.unpack_inline_message_id(value) is None:
            return ""
    except Exception:
        return ""
    return value[:128]


def _unpack_inline_id(value: Any) -> Any | None:
    try:
        from backend.helper import inline_engine
        return inline_engine.unpack_inline_message_id(value)
    except Exception:
        return None


def _inline_message_number(inline_id: Any) -> int:
    try:
        from backend.helper import inline_engine
        return inline_engine.inline_message_message_id(inline_id)
    except Exception:
        return 0


def _hostname(url: str) -> str:
    try:
        return urlsplit(url).hostname or "source"
    except Exception:
        return "source"


def normalize_sources(sources: Any) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    if not isinstance(sources, list):
        return result
    for item in sources:
        if not isinstance(item, dict):
            continue
        url = _valid_source_url(item.get("url"))
        if not url or url in seen:
            continue
        seen.add(url)
        title = " ".join(str(item.get("title") or "").split())[:80] or _hostname(url)
        result.append({
            "title": title,
            "url": url,
            "kind": str(item.get("kind") or "web")[:16],
            "tool": str(item.get("tool") or "")[:32],
        })
        if len(result) >= MAX_SOURCES:
            break
    return result


def extract_sources(result: Any) -> list[dict[str, str]]:
    """Extract real source records from a completed engine result.

    Only URLs actually returned by the web tools (or explicit source records)
    become buttons; nothing is synthesized.
    """
    metadata = getattr(result, "metadata", None) if result is not None else None
    if not isinstance(metadata, dict):
        return []
    found: list[dict[str, str]] = []
    direct = metadata.get("sources")
    if isinstance(direct, list):
        found.extend(item for item in direct if isinstance(item, dict))
    for entry in metadata.get("tool_results") or []:
        if not isinstance(entry, dict):
            continue
        tool = str(entry.get("tool_name") or "")
        data = entry.get("data")
        if not isinstance(data, dict):
            continue
        if tool == "web_search" or isinstance(data.get("results"), list):
            for item in data.get("results") or []:
                if not isinstance(item, dict):
                    continue
                url = item.get("url")
                title = item.get("title") or ""
                if _valid_source_url(url):
                    found.append({
                        "title": title,
                        "url": url,
                        "kind": "search",
                        "tool": tool or "web_search",
                    })
        if tool == "web_fetch":
            url = data.get("final_url") or data.get("url")
            if _valid_source_url(url):
                found.append({
                    "title": data.get("title") or data.get("site_name") or "",
                    "url": url,
                    "kind": "page",
                    "tool": "web_fetch",
                })
    return normalize_sources(found)


# ── Response interaction capabilities ───────────────────────────────────────

CAPABILITY_KEYS: tuple[str, ...] = (
    "sources",
    "continue_search",
    "answer_is_wrong",
    "chat_mode",
    "dismiss",
)

#: Tools that read the web (they can offer additional sources/research).
_SEARCH_TOOLS = frozenset({"web_search", "web_fetch"})

#: Tools whose answer is informational/read-only, so re-checking the answer
#: through the AI engine cannot repeat a side effect. Every other registered
#: tool (and any unknown future tool) is treated as non-retryable.
_RETRY_SAFE_TOOLS = frozenset({
    "list_recent_messages",
    "bio_show",
    "get_bio",
    "username_show",
    "search",
    "list_saves",
    "database_stats",
    "account_show",
    "settings_get",
    "organize_list",
    "web_search",
    "web_fetch",
    "task_list",
    "task_inspect",
    "todo_find",
    "todo_step_list",
    "preview_save",
    "translate_history",
    "summarize_history",
    "memory_list",
})


def optimistic_capabilities() -> dict[str, bool]:
    """Transient placeholder keyboard before the final answer is known."""
    return {key: True for key in CAPABILITY_KEYS}


def _sanitize_capabilities(raw: Any) -> dict[str, bool] | None:
    if not isinstance(raw, dict):
        return None
    caps: dict[str, bool] = {}
    for key in CAPABILITY_KEYS:
        if key in raw:
            caps[key] = bool(raw.get(key))
        else:
            caps[key] = key in ("chat_mode", "dismiss")
    return caps


def _result_tool_names(result: Any) -> list[str]:
    metadata = getattr(result, "metadata", None) if result is not None else None
    if not isinstance(metadata, dict):
        return []
    names: list[str] = []
    for entry in metadata.get("tool_results") or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("tool_name") or "").strip()
        if name:
            names.append(name)
    return names


def interaction_capabilities(
    result: Any = None,
    *,
    sources: Any = None,
    mode: str = chat_modes.MODE_EDIT,
) -> dict[str, bool]:
    """Buttons that can perform a meaningful action for this response.

    Sources need real stored web records. Continue Search needs a search-backed
    operation. Answer Is Wrong is offered only when no side-effecting tool ran
    (re-running the prompt must not duplicate a mutation). Chat mode is always
    meaningful in the conversation flow, and Dismiss is meaningful whenever the
    interaction message is owned/removable by the acting principal.
    """
    source_list = (
        normalize_sources(sources) if sources is not None
        else extract_sources(result)
    )
    tool_names = set(_result_tool_names(result))
    search_backed = bool(source_list) or bool(tool_names & _SEARCH_TOOLS)
    retry_safe = not tool_names or tool_names <= _RETRY_SAFE_TOOLS
    return {
        "sources": bool(source_list),
        "continue_search": search_backed,
        "answer_is_wrong": retry_safe,
        "chat_mode": True,
        "dismiss": True,
    }


def _record_capabilities(record: dict[str, Any]) -> dict[str, bool]:
    caps = _sanitize_capabilities(record.get("capabilities"))
    if caps is not None:
        return caps
    # Legacy records without stored capabilities keep their former controls,
    # except Sources stays tied to real stored source records.
    return {
        "sources": bool(normalize_sources(record.get("sources"))),
        "continue_search": True,
        "answer_is_wrong": True,
        "chat_mode": True,
        "dismiss": True,
    }


def _merge_capabilities(
    previous: dict[str, Any] | None,
    result: Any,
    *,
    sources: Any,
) -> dict[str, bool]:
    prior = _record_capabilities(previous or {})
    current = interaction_capabilities(result, sources=sources)
    return {
        "sources": bool(normalize_sources(sources)),
        "continue_search": bool(prior.get("continue_search")) or current["continue_search"],
        "answer_is_wrong": bool(prior.get("answer_is_wrong")) and current["answer_is_wrong"],
        "chat_mode": bool(prior.get("chat_mode")) or current["chat_mode"],
        "dismiss": bool(prior.get("dismiss")) or current["dismiss"],
    }


# ── Durable request registry ────────────────────────────────────────────────


def _empty_cache() -> dict[str, dict[str, Any]]:
    return {}


def _sanitize_record(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    request_id = raw.get("id")
    if not _valid_request_id(request_id):
        return None
    mode = chat_modes.normalize_mode(raw.get("mode"))
    if mode not in chat_modes.MODES:
        # Legacy/obsolete values (for example the removed hybrid mode) are
        # loaded safely as the default edit flow instead of failing.
        mode = chat_modes.MODE_EDIT
    helper_ids = []
    raw_ids = raw.get("helper_message_ids")
    if isinstance(raw_ids, list):
        for item in raw_ids:
            msg_id = _safe_int(item)
            if msg_id > 0 and msg_id not in helper_ids:
                helper_ids.append(msg_id)
            if len(helper_ids) >= MAX_HELPER_MESSAGES:
                break
    prompt = _bounded_text(raw.get("prompt"), PROMPT_LIMIT)
    display_prompt = (
        _bounded_text(raw.get("display_prompt"), PROMPT_LIMIT)
        if "display_prompt" in raw else prompt
    )
    companion = _bounded_text(raw.get("companion_text"), 4096)
    derived_companion = (
        "companion_text" not in raw
        and isinstance(raw.get("companion_font"), str)
    )
    if derived_companion:
        companion = _reconstruct_companion(
            prompt, raw.get("companion_mode"), raw.get("companion_font")
        )
    rendered_chunks: list[str] = []
    total = 0
    raw_chunks = raw.get("rendered_chunks")
    if "rendered_chunks" not in raw and (
        "companion_text" in raw or derived_companion
    ):
        raw_chunks = [companion] if companion else []
    if isinstance(raw_chunks, list):
        for item in raw_chunks:
            if not isinstance(item, str):
                continue
            remaining = MAX_RESPONSE_CHARS - total
            if remaining <= 0:
                break
            chunk = item[:remaining]
            rendered_chunks.append(chunk)
            total += len(chunk)
    response_text = (
        _bounded_text(raw.get("response_text"), MAX_RESPONSE_CHARS)
        if "response_text" in raw else "".join(rendered_chunks)
    )
    return {
        "id": request_id,
        "owner_id": _safe_int(raw.get("owner_id")),
        "chat_id": _safe_int(raw.get("chat_id")),
        "message_id": _safe_int(raw.get("message_id")),
        "mode": mode,
        "prompt": prompt,
        "display_prompt": display_prompt,
        "show_question": bool(raw.get("show_question", False)),
        "status": _bounded_text(str(raw.get("status") or "registered"), 32) or "registered",
        "original_deleted": bool(raw.get("original_deleted", False)),
        "helper_chat_id": _safe_int(raw.get("helper_chat_id")),
        "helper_message_ids": helper_ids,
        "inline_message_id": _normalize_inline_message_id(raw.get("inline_message_id")),
        "final_message_id": _safe_int(raw.get("final_message_id")),
        "answer_message_id": _safe_int(raw.get("answer_message_id")),
        "rendered_chunks": rendered_chunks,
        "response_text": response_text,
        "companion_text": companion,
        "sources": normalize_sources(raw.get("sources")),
        "capabilities": _sanitize_capabilities(raw.get("capabilities")),
        "closed": bool(raw.get("closed", False)),
        "created_at": _bounded_text(str(raw.get("created_at") or ""), 64),
        "updated_at": _bounded_text(str(raw.get("updated_at") or ""), 64),
    }


def _record_sort_key(record: dict[str, Any]) -> tuple[str, str]:
    return (
        str(record.get("updated_at") or record.get("created_at") or ""),
        str(record.get("created_at") or ""),
    )


def _prune(requests: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Apply the approved terminal retention policy.

    Active requests (and unknown future statuses) are always kept. Closed
    records are deleted immediately. Completed and failed history is bounded:
    only the latest completed interaction and at most ten recent failure
    summaries remain.
    """
    active: dict[str, dict[str, Any]] = {}
    completed: list[tuple[str, int, dict[str, Any]]] = []
    failures: list[tuple[str, int, dict[str, Any]]] = []
    for index, (request_id, record) in enumerate(requests.items()):
        status = str(record.get("status") or "")
        if status in _ACTIVE_STATUSES or status not in ("completed", "failed", "closed"):
            active[request_id] = record
        elif status == "closed":
            continue
        elif status == "failed":
            if record.get("closed"):
                continue
            failures.append((request_id, index, record))
        else:  # completed
            if record.get("closed"):
                continue
            completed.append((request_id, index, record))
    completed.sort(
        key=lambda item: (_record_sort_key(item[2]), item[1]), reverse=True,
    )
    failures.sort(
        key=lambda item: (_record_sort_key(item[2]), item[1]), reverse=True,
    )
    kept: dict[str, dict[str, Any]] = dict(active)
    for request_id, _index, record in completed[:MAX_RETAINED_COMPLETED]:
        kept[request_id] = record
    for request_id, _index, record in failures[:MAX_FAILURE_SUMMARIES]:
        kept[request_id] = record
    return kept


def _bound_failure_record(record: dict[str, Any]) -> dict[str, Any]:
    """Keep only bounded diagnostic/recovery fields for a failure summary."""
    summary = dict(record)
    prompt = _bounded_text(record.get("prompt"), FAILURE_PROMPT_LIMIT)
    display_prompt = _bounded_text(
        record.get("display_prompt"), FAILURE_PROMPT_LIMIT,
    )
    summary["prompt"] = prompt
    summary["display_prompt"] = display_prompt or prompt
    summary["response_text"] = _bounded_text(
        record.get("response_text"), FAILURE_RESPONSE_LIMIT,
    )
    chunks: list[str] = []
    total = 0
    for item in record.get("rendered_chunks") or []:
        if not isinstance(item, str):
            continue
        remaining = FAILURE_RESPONSE_LIMIT - total
        if remaining <= 0:
            break
        chunk = item[:remaining]
        chunks.append(chunk)
        total += len(chunk)
    summary["rendered_chunks"] = chunks
    summary["companion_text"] = _bounded_text(
        record.get("companion_text"), FAILURE_COMPANION_LIMIT,
    )
    summary["sources"] = normalize_sources(record.get("sources"))[:FAILURE_MAX_SOURCES]
    ids: list[int] = []
    for item in record.get("helper_message_ids") or []:
        msg_id = _safe_int(item)
        if msg_id > 0 and msg_id not in ids:
            ids.append(msg_id)
        if len(ids) >= MAX_HELPER_MESSAGES:
            break
    summary["helper_message_ids"] = ids
    summary["inline_message_id"] = _normalize_inline_message_id(
        record.get("inline_message_id")
    )
    summary.pop("companion_mode", None)
    summary.pop("companion_font", None)
    return summary


def _stored_json(record: dict[str, Any]) -> str:
    return json.dumps(record, separators=(",", ":"), sort_keys=True)


def _fit_failure_storage(
    stored: dict[str, Any], *, limit: int | None = None,
) -> dict[str, Any]:
    """Guarantee one stored failure summary stays under the byte ceiling."""
    if limit is None:
        limit = int(MAX_FAILURE_SUMMARY_BYTES)
    limit = max(256, int(limit))
    if len(_stored_json(stored).encode("utf-8")) <= limit:
        return stored
    trimmed = dict(stored)
    for key in ("companion_text", "companion_mode", "companion_font"):
        trimmed.pop(key, None)
        if len(_stored_json(trimmed).encode("utf-8")) <= limit:
            return trimmed
    if "sources" in trimmed:
        trimmed.pop("sources", None)
        if len(_stored_json(trimmed).encode("utf-8")) <= limit:
            return trimmed
    if "rendered_chunks" in trimmed:
        trimmed.pop("rendered_chunks", None)
        if len(_stored_json(trimmed).encode("utf-8")) <= limit:
            return trimmed
    if "display_prompt" in trimmed:
        trimmed.pop("display_prompt", None)
        if len(_stored_json(trimmed).encode("utf-8")) <= limit:
            return trimmed
    for key in ("response_text", "prompt"):
        value = trimmed.get(key)
        if not isinstance(value, str) or not value:
            continue
        while value and len(_stored_json(trimmed).encode("utf-8")) > limit:
            excess = len(_stored_json(trimmed).encode("utf-8")) - limit
            new_len = max(0, len(value) - max(1, excess))
            if new_len >= len(value):
                break
            value = value[:new_len]
            trimmed[key] = value
            if new_len == 0:
                trimmed.pop(key, None)
                break
        if len(_stored_json(trimmed).encode("utf-8")) <= limit:
            return trimmed
    return trimmed


def _failure_storage_record(record: dict[str, Any]) -> dict[str, Any]:
    return _fit_failure_storage(_storage_record(_bound_failure_record(record)))


def _bounded_failure_record(record: dict[str, Any]) -> dict[str, Any]:
    limit = int(MAX_FAILURE_SUMMARY_BYTES)
    stored = _failure_storage_record(record)
    restored = _sanitize_record(stored)
    if restored is None:
        return _bound_failure_record(record)
    for _ in range(6):
        size = len(_stored_json(restored).encode("utf-8"))
        if size <= limit:
            break
        stored = _fit_failure_storage(
            stored, limit=max(256, limit - (size - limit) - 32),
        )
        next_restored = _sanitize_record(stored)
        if next_restored is None:
            break
        restored = next_restored
    return restored


def _closed_tombstone(record: dict[str, Any]) -> dict[str, Any]:
    """Compact in-memory only record for idempotent close/expired notices."""
    return {
        "id": str(record.get("id") or ""),
        "owner_id": _safe_int(record.get("owner_id")),
        "chat_id": _safe_int(record.get("chat_id")),
        "message_id": _safe_int(record.get("message_id")),
        "mode": chat_modes.normalize_mode(record.get("mode")),
        "status": _bounded_text(str(record.get("status") or "closed"), 32),
        "closed": True,
        "original_deleted": bool(record.get("original_deleted", False)),
        "helper_chat_id": _safe_int(record.get("helper_chat_id")),
        "helper_message_ids": list(record.get("helper_message_ids") or []),
        "inline_message_id": _normalize_inline_message_id(
            record.get("inline_message_id")
        ),
        "final_message_id": _safe_int(record.get("final_message_id")),
        "answer_message_id": _safe_int(record.get("answer_message_id")),
        "capabilities": _sanitize_capabilities(record.get("capabilities")),
    }


def _remember_closed(records: dict[str, dict[str, Any]]) -> None:
    for request_id, record in records.items():
        if not (record.get("closed") or record.get("status") == "closed"):
            continue
        _closed_tombstones.pop(request_id, None)
        _closed_tombstones[request_id] = _closed_tombstone(record)
    while len(_closed_tombstones) > _CLOSED_TOMBSTONE_LIMIT:
        _closed_tombstones.pop(next(iter(_closed_tombstones)))


def _parse(document: str | None) -> dict[str, dict[str, Any]]:
    if not isinstance(document, str) or not document.strip():
        return _empty_cache()
    try:
        payload = json.loads(document)
    except (TypeError, ValueError):
        return _empty_cache()
    if not isinstance(payload, dict) or payload.get("schema_version") != SCHEMA_VERSION:
        return _empty_cache()
    raw_requests = payload.get("requests")
    if not isinstance(raw_requests, dict):
        return _empty_cache()
    parsed: dict[str, dict[str, Any]] = {}
    for request_id, raw_record in raw_requests.items():
        record = _sanitize_record(raw_record)
        if record is None or record["id"] != request_id:
            continue
        if record.get("status") == "failed":
            record = _bounded_failure_record(record)
        parsed[request_id] = record
    return _prune(parsed)


def _storage_record(record: dict[str, Any]) -> dict[str, Any]:
    """Drop only losslessly reconstructible copies from one persisted record.

    A request carries both the raw ``response_text`` and the rendered
    ``rendered_chunks`` / ``companion_text`` used by the Telegram surface, and
    both ``prompt`` and ``display_prompt``. They are frequently identical. A
    generated companion text is also a deterministic rendering of the stored
    prompt, its mode label and the dashboard font active at generation time.
    The stored JSON keeps one copy plus the small mode/font marker and
    ``_sanitize_record`` reconstructs the missing fields on read. Old documents
    with explicit fields remain fully readable, and arbitrary custom companion
    text is still stored verbatim.
    """
    stored = dict(record)
    prompt = stored.get("prompt")
    if isinstance(prompt, str) and stored.get("display_prompt") == prompt:
        stored.pop("display_prompt", None)
    chunks = stored.get("rendered_chunks")
    response = stored.get("response_text")
    if (
        isinstance(response, str)
        and isinstance(chunks, list)
        and chunks
        and all(isinstance(item, str) for item in chunks)
        and "".join(chunks) == response
    ):
        stored.pop("response_text", None)
    companion = stored.get("companion_text")
    generated = _derive_generated_companion(prompt, companion)
    if generated is not None:
        mode_text, font_key = generated
        stored.pop("companion_text", None)
        stored["companion_mode"] = mode_text
        stored["companion_font"] = font_key
    if (
        isinstance(companion, str)
        and companion
        and isinstance(chunks, list)
        and chunks == [companion]
    ):
        stored.pop("rendered_chunks", None)
    return stored


def _record_for_storage(record: dict[str, Any]) -> dict[str, Any]:
    if record.get("status") == "failed":
        return _failure_storage_record(record)
    return _storage_record(record)


def _render_document(requests: dict[str, dict[str, Any]]) -> str:
    kept = _prune(requests)
    return json.dumps(
        {
            "schema_version": SCHEMA_VERSION,
            "requests": {
                request_id: _record_for_storage(record)
                for request_id, record in kept.items()
            },
            "updated_at": _now(),
        },
        separators=(",", ":"),
        sort_keys=True,
    )


async def _load_locked() -> None:
    global _loaded, _readable, _cache
    try:
        raw, readable = await db_client.settings_document_state(DOCUMENT_KEY)
    except Exception as exc:  # noqa: BLE001
        _log_stage_failure("-", "registry_load", exc)
        raw, readable = None, False
    _cache = _parse(raw) if readable else _empty_cache()
    _readable = bool(readable)
    _loaded = True


async def load() -> None:
    async with _lock:
        await _load_locked()


async def ensure_loaded() -> None:
    global _loaded
    if _loaded:
        return
    async with _lock:
        if not _loaded:
            await _load_locked()


def reset_for_tests() -> None:
    global _loaded, _readable, _cache
    for task in list(_followup_tasks.values()):
        if not task.done():
            task.cancel()
    _followup_tasks.clear()
    _followups_inflight.clear()
    _pending_requests.clear()
    _closed_tombstones.clear()
    _loaded = False
    _readable = False
    _cache = _empty_cache()


def _new_request_id() -> str:
    for _ in range(8):
        candidate = secrets.token_hex(5)
        if (
            candidate not in _cache
            and candidate not in _pending_requests
            and candidate not in _closed_tombstones
        ):
            return candidate
    return secrets.token_hex(6)[:10]


def _make_request_record(
    *,
    owner_id: int,
    chat_id: int,
    message_id: int,
    mode: str,
    prompt: str,
    display_prompt: str,
    show_question: bool,
    capabilities: dict[str, Any] | None = None,
    request_id: str = "",
) -> dict[str, Any]:
    now = _now()
    return {
        "id": request_id or _new_request_id(),
        "owner_id": _safe_int(owner_id),
        "chat_id": _safe_int(chat_id),
        "message_id": _safe_int(message_id),
        "mode": mode,
        "prompt": _bounded_text(prompt, PROMPT_LIMIT),
        "display_prompt": _bounded_text(display_prompt or prompt, PROMPT_LIMIT),
        "show_question": bool(show_question),
        "status": "registered",
        "original_deleted": False,
        "helper_chat_id": 0,
        "helper_message_ids": [],
        "inline_message_id": "",
        "rendered_chunks": [],
        "response_text": "",
        "companion_text": "",
        "sources": [],
        "capabilities": _sanitize_capabilities(capabilities),
        "closed": False,
        "created_at": now,
        "updated_at": now,
    }


async def register_request(
    *,
    owner_id: int,
    chat_id: int,
    message_id: int,
    mode: str,
    prompt: str,
    display_prompt: str,
    show_question: bool,
    capabilities: dict[str, Any] | None = None,
    initial: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Persist one request record BEFORE any original-message deletion."""
    global _loaded, _readable, _cache
    if not _safe_int(chat_id):
        return None, "Unknown chat."
    normalized = chat_modes.normalize_mode(mode)
    if normalized not in chat_modes.MODES:
        return None, "Unknown interaction mode."
    async with _lock:
        if not _loaded:
            await _load_locked()
        if not _readable:
            return None, "The request registry could not be read; the original message was kept."
        updated = deepcopy(_cache)
        request_id = _new_request_id()
        record = _make_request_record(
            owner_id=owner_id, chat_id=chat_id, message_id=message_id,
            mode=normalized, prompt=prompt, display_prompt=display_prompt,
            show_question=show_question, capabilities=capabilities,
            request_id=request_id,
        )
        if initial:
            _apply_updates(record, initial)
        updated[request_id] = record
        updated = _prune(updated)
        if request_id not in updated:
            return None, "The request registry is full."
        written = await db_client.settings_document_write(
            DOCUMENT_KEY, _render_document(updated)
        )
        if not written:
            return None, "The request registry refused the write; the original message was kept."
        _cache = updated
        _loaded = True
        return deepcopy(record), ""


async def _prepare_replace_request(
    *,
    owner_id: int,
    chat_id: int,
    message_id: int,
    mode: str,
    prompt: str,
    display_prompt: str,
    show_question: bool,
    capabilities: dict[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Build an in-memory Replace request for the pre-deletion handoff write."""
    if not _safe_int(chat_id):
        return None, "Unknown chat."
    normalized = chat_modes.normalize_mode(mode)
    if normalized not in chat_modes.MODES:
        return None, "Unknown interaction mode."
    async with _lock:
        if not _loaded:
            await _load_locked()
        if not _readable:
            return None, "The request registry could not be read; the original message was kept."
        request_id = _new_request_id()
        record = _make_request_record(
            owner_id=owner_id, chat_id=chat_id, message_id=message_id,
            mode=normalized, prompt=prompt, display_prompt=display_prompt,
            show_question=show_question, capabilities=capabilities,
            request_id=request_id,
        )
        _pending_requests[request_id] = deepcopy(record)
        return deepcopy(record), ""


async def _persist_pending_request(
    request_id: str, **fields: Any,
) -> bool:
    global _loaded, _readable, _cache
    if not _valid_request_id(request_id):
        return False
    async with _lock:
        pending = _pending_requests.get(request_id)
        if not isinstance(pending, dict):
            return False
        updated = deepcopy(_cache)
        record = deepcopy(pending)
        _apply_updates(record, fields)
        if record.get("status") == "failed":
            record = _bounded_failure_record(record)
        updated[request_id] = record
        updated = _prune(updated)
        written = await db_client.settings_document_write(
            DOCUMENT_KEY, _render_document(updated)
        )
        if not written:
            return False
        _pending_requests.pop(request_id, None)
        _cache = updated
        _loaded = True
        return True


async def _discard_pending_request(
    request_id: str, *, failure_fields: dict[str, Any] | None = None,
) -> bool:
    """Drop an unpersisted request, optionally retaining a compact failure."""
    global _loaded, _readable, _cache
    async with _lock:
        pending = _pending_requests.pop(request_id, None)
        if not isinstance(pending, dict) or not failure_fields:
            return True
        updated = deepcopy(_cache)
        record = deepcopy(pending)
        _apply_updates(record, failure_fields)
        if record.get("status") == "failed":
            record = _bounded_failure_record(record)
        updated[request_id] = record
        updated = _prune(updated)
        if request_id not in updated:
            return True
        written = await db_client.settings_document_write(
            DOCUMENT_KEY, _render_document(updated)
        )
        if not written:
            return False
        _cache = updated
        _loaded = True
        return True


async def get_request(request_id: str) -> dict[str, Any] | None:
    if not _valid_request_id(request_id):
        return None
    pending = _pending_requests.get(request_id)
    if isinstance(pending, dict):
        return deepcopy(pending)
    await ensure_loaded()
    record = _cache.get(request_id)
    if isinstance(record, dict):
        return deepcopy(record)
    tombstone = _closed_tombstones.get(request_id)
    return deepcopy(tombstone) if isinstance(tombstone, dict) else None


def _apply_updates(record: dict[str, Any], fields: dict[str, Any]) -> None:
    if "status" in fields:
        record["status"] = _bounded_text(str(fields["status"] or ""), 32) or record["status"]
    if "original_deleted" in fields:
        record["original_deleted"] = bool(fields["original_deleted"])
    if "closed" in fields:
        record["closed"] = bool(fields["closed"])
    if "helper_chat_id" in fields:
        record["helper_chat_id"] = _safe_int(fields["helper_chat_id"])
    if "helper_message_ids" in fields:
        ids: list[int] = []
        for item in fields["helper_message_ids"] or []:
            msg_id = _safe_int(item)
            if msg_id > 0 and msg_id not in ids:
                ids.append(msg_id)
            if len(ids) >= MAX_HELPER_MESSAGES:
                break
        record["helper_message_ids"] = ids
    if "inline_message_id" in fields:
        record["inline_message_id"] = _normalize_inline_message_id(
            fields["inline_message_id"]
        )
    if "final_message_id" in fields:
        record["final_message_id"] = _safe_int(fields["final_message_id"])
    if "answer_message_id" in fields:
        record["answer_message_id"] = _safe_int(fields["answer_message_id"])
    if "rendered_chunks" in fields:
        chunks: list[str] = []
        total = 0
        for item in fields["rendered_chunks"] or []:
            if not isinstance(item, str):
                continue
            remaining = MAX_RESPONSE_CHARS - total
            if remaining <= 0:
                break
            chunk = item[:remaining]
            chunks.append(chunk)
            total += len(chunk)
        record["rendered_chunks"] = chunks
    if "response_text" in fields:
        record["response_text"] = _bounded_text(
            fields["response_text"], MAX_RESPONSE_CHARS
        )
    if "companion_text" in fields:
        record["companion_text"] = _bounded_text(fields["companion_text"], 4096)
    if "sources" in fields:
        record["sources"] = normalize_sources(fields["sources"])
    if "capabilities" in fields:
        record["capabilities"] = _sanitize_capabilities(fields["capabilities"])
    if "display_prompt" in fields:
        record["display_prompt"] = _bounded_text(
            fields["display_prompt"], PROMPT_LIMIT
        )
    if "show_question" in fields:
        record["show_question"] = bool(fields["show_question"])
    record["updated_at"] = _now()


async def update_request(request_id: str, **fields: Any) -> bool:
    global _loaded, _readable, _cache
    if not _valid_request_id(request_id):
        return False
    async with _lock:
        if not _loaded:
            await _load_locked()
        if not _readable:
            return False
        updated = deepcopy(_cache)
        record = updated.get(request_id)
        if not isinstance(record, dict):
            return False
        before = deepcopy(record)
        _apply_updates(record, fields)
        if all(
            record.get(key) == before.get(key)
            for key in set(record) | set(before)
            if key != "updated_at"
        ):
            return True
        if record.get("status") == "failed":
            record = _bounded_failure_record(record)
            updated[request_id] = record
        pre_prune = updated
        pruned = _prune(updated)
        dropped = {
            rid: rec for rid, rec in pre_prune.items() if rid not in pruned
        }
        written = await db_client.settings_document_write(
            DOCUMENT_KEY, _render_document(pruned)
        )
        if not written:
            return False
        _cache = pruned
        _remember_closed(dropped)
        _loaded = True
        return True


# ── Helper-Bot transport ────────────────────────────────────────────────────


def _helper_client() -> Any:
    try:
        from backend.helper.client import get_client
        return get_client()
    except Exception:
        return None


_last_self_client: Any = None


def _remember_self_client(client: Any) -> None:
    global _last_self_client
    if client is not None:
        _last_self_client = client


def _self_client() -> Any:
    if _last_self_client is not None:
        return _last_self_client
    try:
        from backend.helper import inline_engine
        return inline_engine.get_self_client()
    except Exception:
        return None


async def _rpc(coro, label: str, timeout: float = HELPER_RPC_TIMEOUT_S) -> Any:
    from backend.helper.rpc_timeout import rpc_await
    return await rpc_await(coro, timeout=timeout, label=label)


def _helper_peer(chat_id: int) -> tuple[Any, str]:
    """Peer a Helper Bot can address from a marked Telegram chat id.

    A bot's StringSession persists no entities, so passing a supergroup's
    ``-100...`` id to Telethon calls ``get_input_entity`` and raises
    ``ValueError`` for PeerChannel. Telegram's peer contract lets bots use
    a zero access hash for a user or channel/supergroup when no access hash
    is cached, so pass an explicit input peer instead of letting Telethon
    guess. Basic groups need no access hash.
    """
    from telethon import utils as tl_utils
    from telethon.tl import types as tl_types

    raw = int(chat_id)
    if not raw:
        return raw, "plain"
    real_id, peer_type = tl_utils.resolve_id(raw)
    if peer_type is tl_types.PeerChannel:
        return (
            tl_types.InputPeerChannel(channel_id=real_id, access_hash=0),
            "channel_zero_hash",
        )
    if peer_type is tl_types.PeerChat:
        return tl_types.InputPeerChat(chat_id=real_id), "chat"
    if peer_type is tl_types.PeerUser:
        return (
            tl_types.InputPeerUser(user_id=real_id, access_hash=0),
            "user_zero_hash",
        )
    return raw, "plain"


def _sent_helper_coords(
    sent: Any, fallback_chat_id: int = 0, original_message_id: int = 0,
) -> tuple[int, int]:
    """The actual Helper chat/message coordinates, never the user's message."""
    if sent is None:
        return 0, 0
    chat_id = _safe_int(getattr(sent, "chat_id", 0)) or _safe_int(fallback_chat_id)
    msg_id = _safe_int(getattr(sent, "id", 0))
    forbidden = _safe_int(original_message_id)
    if msg_id <= 0 or (forbidden and msg_id == forbidden):
        return 0, 0
    if not chat_id:
        return 0, 0
    return chat_id, msg_id


def _built_buttons(raw_rows: list) -> list | None:
    if not raw_rows:
        return None
    from backend.helper.panel_render import render_edit
    _text, built = render_edit("", "", raw_rows)
    return built or None


def _styled_body(body: str, raw_rows: list | None = None) -> tuple[str, list | None]:
    from backend.helper.panel_render import render_edit
    text, built = render_edit("", body, raw_rows or [])
    return text, (built or None)


async def _send_inline_replace_panel(
    client: Any, chat_id: int, request_id: str, forbidden_message_id: int = 0,
    owner_id: int = 0,
) -> tuple[int, int, str]:
    """Send Replace's placeholder through the working @HelperBot inline flow.

    The Self-Bot issues the inline query and clicks the first Helper result,
    exactly like every menu panel. The resulting message is sent by the owner's
    account with the Helper Bot as its via_bot and carries the Helper Bot's
    native inline keyboard. No direct channel send is made by the Helper Bot.

    The message is an inline-bot message: the owner's account cannot edit it
    with chat/message ids, so the Helper Bot needs Telegram's
    InputBotInlineMessageID. It arrives as updateBotInlineSend.msg_id for this
    exact query/owner; the waiter is registered BEFORE the click. Without a
    matching identity the just-sent Working message is removed and the caller
    falls back to Edit mode with the original message kept.
    Returns ``(chat_id, message_id, packed_inline_message_id)`` or zeros.
    """
    from backend.helper import inline_engine

    target = client if client is not None else inline_engine.get_self_client()
    if target is None:
        logger.warning(
            "[AI_INTERACTION] request=%s stage=inline_panel failed "
            "exc=SelfClientUnavailable",
            request_id or "-",
        )
        return 0, 0, ""
    query = f"ai_replace:{request_id}"
    waiter: asyncio.Future | None = None
    try:
        waiter = inline_engine.expect_inline_send(query, owner_id)
    except Exception as exc:  # noqa: BLE001 — identity wait is a replace stage
        _log_stage_failure(
            request_id, "inline_identity_wait", exc,
            chat_id=_safe_int(chat_id),
        )
    try:
        try:
            success, msg_chat_id, msg_id, _inline_attr = await _rpc(
                inline_engine.trigger(target, chat_id, query),
                label="ai_interaction.inline_panel",
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — inline handoff is a replace stage
            _log_stage_failure(
                request_id, "inline_panel", exc, chat_id=_safe_int(chat_id),
            )
            return 0, 0, ""
        sent_id = _safe_int(msg_id)
        if not success or sent_id <= 0:
            logger.warning(
                "[AI_INTERACTION] request=%s stage=inline_panel failed "
                "exc=InlinePanelUnavailable chat=%s",
                request_id or "-", _safe_int(chat_id),
            )
            return 0, 0, ""
        forbidden = _safe_int(forbidden_message_id)
        if forbidden and sent_id == forbidden:
            logger.warning(
                "[AI_INTERACTION] request=%s stage=inline_panel failed "
                "exc=ReusedUserMessageId chat=%s msg=%s",
                request_id or "-", _safe_int(chat_id), sent_id,
            )
            return 0, 0, ""
        sent_chat = _safe_int(msg_chat_id) or _safe_int(chat_id)
        inline_obj = None
        if waiter is not None:
            try:
                inline_obj = await asyncio.wait_for(
                    asyncio.shield(waiter), timeout=INLINE_ID_WAIT_S,
                )
            except asyncio.TimeoutError:
                inline_obj = None
            except asyncio.CancelledError:
                raise
            except Exception:
                inline_obj = None
        packed = ""
        actual_msg_id = 0
        if inline_obj is not None:
            packed = inline_engine.pack_inline_message_id(inline_obj)
            actual_msg_id = inline_engine.inline_message_message_id(inline_obj)
        if not packed or actual_msg_id != sent_id:
            reason = (
                "InlineIdMissing" if not packed else "InlineMessageIdMismatch"
            )
            logger.warning(
                "[AI_INTERACTION] request=%s stage=inline_identity failed exc=%s "
                "chat=%s msg=%s inline_msg=%s hint=enable_inline_feedback",
                request_id or "-", reason, sent_chat, sent_id, actual_msg_id,
            )
            await _delete_self_messages(
                sent_chat, [sent_id], request_id=request_id,
                stage="inline_identity_cleanup", client=target,
            )
            return 0, 0, ""
        logger.info(
            "[AI_INTERACTION] request=%s stage=inline_panel sent chat=%s msg=%s "
            "inline_msg=%s identity=ok",
            request_id or "-", sent_chat, sent_id, actual_msg_id,
        )
        return sent_chat, sent_id, packed
    finally:
        inline_engine.discard_inline_send_waiter(query, owner_id, waiter)


async def _edit_inline_message(
    inline_id: Any, text: str,
    *, rows: list,
    request_id: str = "", stage: str = "inline_edit",
    helper: Any = None,
) -> bool:
    """Edit the Helper Bot's own via-bot inline message in place.

    This is messages.editInlineBotMessage addressed by the captured
    InputBotInlineMessageID. Every edit MUST carry its explicit reply_markup:
    Telegram removes the inline keyboard when the edit has no reply_markup
    (Telethon sends no markup for ``buttons=None``). ``rows`` is the exact
    keyboard for this edit: the compact 3+2 answer keyboard for progress and
    final delivery, or the view's own keyboard for an intentional callback
    change. An empty keyboard is refused rather than sent and losing buttons.
    """
    target = helper if helper is not None else _helper_client()
    if target is None or inline_id is None:
        logger.warning(
            "[AI_INTERACTION] request=%s stage=%s failed exc=%s",
            request_id or "-", stage,
            "HelperUnavailable" if target is None else "InlineMessageIdMissing",
        )
        return False
    buttons = _built_buttons(rows or [])
    if not buttons:
        logger.warning(
            "[AI_INTERACTION] request=%s stage=%s failed exc=EmptyInlineKeyboard "
            "inline_msg=%s",
            request_id or "-", stage, _inline_message_number(inline_id),
        )
        return False
    try:
        result = await _rpc(
            target.edit_message(
                inline_id, text=text, buttons=buttons, link_preview=False,
            ),
            label="ai_interaction.inline_edit",
        )
        if result is False:
            logger.warning(
                "[AI_INTERACTION] request=%s stage=%s failed exc=InlineEditRefused "
                "inline_msg=%s",
                request_id or "-", stage, _inline_message_number(inline_id),
            )
            return False
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        if "not modified" in str(exc).lower():
            return True
        _log_stage_failure(
            request_id, stage, exc,
            inline_msg=_inline_message_number(inline_id),
            inline_type=type(inline_id).__name__,
        )
        return False


async def _delete_self_messages(
    chat_id: int, message_ids: list[int],
    *, request_id: str = "", stage: str = "self_delete", client: Any = None,
) -> bool:
    target = client if client is not None else _self_client()
    ids = [int(mid) for mid in message_ids if _safe_int(mid) > 0]
    if not ids:
        return True
    if target is None or not chat_id:
        return False
    try:
        await _rpc(
            target.delete_messages(chat_id, ids),
            label="ai_interaction.self_delete",
        )
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        _log_stage_failure(
            request_id, stage, exc, chat_id=chat_id, count=len(ids),
        )
        return False


async def _send_helper_message(
    chat_id: int, text: str, raw_rows: list | None = None,
    *, request_id: str = "", stage: str = "helper_send",
    forbidden_message_id: int = 0,
) -> Any | None:
    helper = _helper_client()
    if helper is None:
        logger.warning(
            "[AI_INTERACTION] request=%s stage=%s failed exc=HelperUnavailable",
            request_id or "-", stage,
        )
        return None
    try:
        peer, peer_kind = _helper_peer(chat_id)
    except Exception as exc:  # noqa: BLE001 — peer resolution is a handoff stage
        _log_stage_failure(request_id, "helper_peer_resolve", exc, chat_id=chat_id)
        return None
    try:
        sent = await _rpc(
            helper.send_message(peer, text, buttons=_built_buttons(raw_rows or [])),
            label="ai_interaction.helper_send",
        )
        sent_id = _safe_int(getattr(sent, "id", 0))
        if sent_id <= 0:
            logger.warning(
                "[AI_INTERACTION] request=%s stage=%s failed exc=NoMessageId",
                request_id or "-", stage,
            )
            return None
        forbidden = _safe_int(forbidden_message_id)
        if forbidden and sent_id == forbidden:
            logger.warning(
                "[AI_INTERACTION] request=%s stage=%s failed "
                "exc=ReusedUserMessageId chat=%s msg=%s",
                request_id or "-", stage, _safe_int(chat_id), sent_id,
            )
            return None
        sent_chat = _safe_int(getattr(sent, "chat_id", 0)) or _safe_int(chat_id)
        logger.info(
            "[AI_INTERACTION] request=%s stage=%s sent chat=%s msg=%s peer_kind=%s",
            request_id or "-", stage, sent_chat, sent_id, peer_kind,
        )
        return sent
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — helper transport failure is reported
        _log_stage_failure(
            request_id, stage, exc, chat_id=chat_id, peer_kind=peer_kind,
        )
        return None


async def _edit_helper_message(
    chat_id: int, message_id: int, text: str, raw_rows: list | None = None,
    *, request_id: str = "", stage: str = "helper_edit",
) -> bool:
    helper = _helper_client()
    if helper is None or not chat_id or not message_id:
        return False
    try:
        peer, peer_kind = _helper_peer(chat_id)
    except Exception as exc:  # noqa: BLE001
        _log_stage_failure(request_id, "helper_peer_resolve", exc, chat_id=chat_id)
        return False
    try:
        await _rpc(
            helper.edit_message(
                peer, message_id, text, buttons=_built_buttons(raw_rows or []),
            ),
            label="ai_interaction.helper_edit",
        )
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        if "not modified" in str(exc).lower():
            return True
        _log_stage_failure(
            request_id, stage, exc, chat_id=chat_id, msg_id=message_id,
            peer_kind=peer_kind,
        )
        return False


async def _delete_helper_messages(
    chat_id: int, message_ids: list[int],
    *, request_id: str = "", stage: str = "helper_delete",
) -> bool:
    helper = _helper_client()
    if helper is None:
        return False
    ids = [int(mid) for mid in message_ids if _safe_int(mid) > 0]
    if not ids:
        return True
    try:
        peer, peer_kind = _helper_peer(chat_id)
    except Exception as exc:  # noqa: BLE001
        _log_stage_failure(request_id, "helper_peer_resolve", exc, chat_id=chat_id)
        return False
    try:
        await _rpc(
            helper.delete_messages(peer, ids),
            label="ai_interaction.helper_delete",
        )
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        _log_stage_failure(
            request_id, stage, exc, chat_id=chat_id, count=len(ids),
            peer_kind=peer_kind,
        )
        return False


async def _delete_panel_messages(
    record: dict[str, Any], chat_id: int, message_ids: list[int],
    *, request_id: str = "", stage: str = "panel_delete", client: Any = None,
) -> bool:
    """Delete messages by the principal that can actually remove them.

    Replace messages are inline results sent by the owner's own account, so the
    Self-Bot deletes them. Default/Edit interaction messages are Helper-Bot
    sent companions owned by the Helper Bot. Neither path edits or deletes the
    owner's answer message.
    """
    if record.get("mode") == chat_modes.MODE_REPLACE:
        return await _delete_self_messages(
            chat_id, message_ids, request_id=request_id, stage=stage, client=client,
        )
    return await _delete_helper_messages(
        chat_id, message_ids, request_id=request_id, stage=stage,
    )


async def _delete_original(
    client: Any, event: Any, chat_id: int, message_id: int,
    *, request_id: str = "",
) -> bool:
    if not chat_id or not message_id:
        return False
    target = client if client is not None else getattr(event, "client", None)
    if target is not None and hasattr(target, "delete_messages"):
        try:
            await _rpc(
                target.delete_messages(chat_id, [message_id]),
                label="ai_interaction.delete_original",
            )
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _log_stage_failure(
                request_id, "original_delete", exc,
                chat_id=chat_id, msg_id=message_id,
            )
    if event is not None and hasattr(event, "delete"):
        try:
            await _rpc(event.delete(), label="ai_interaction.delete_original_event")
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            _log_stage_failure(
                request_id, "original_delete_event", exc,
                chat_id=chat_id, msg_id=message_id,
            )
    return False


# ── Single-message fitting / summarization ──────────────────────────────────


def _utf16_units(text: str) -> int:
    return len((text or "").encode("utf-16-le")) // 2


def _trim_text(text: str, max_units: int, ellipsis: str = "…") -> str:
    value = str(text or "")
    budget = max(1, int(max_units))
    if _utf16_units(value) <= budget:
        return value
    target = max(1, budget - _utf16_units(ellipsis))
    out: list[str] = []
    used = 0
    for char in value:
        width = _utf16_units(char)
        if used + width > target:
            break
        out.append(char)
        used += width
    trimmed = "".join(out)
    if " " in trimmed or "\n" in trimmed:
        cut = max(trimmed.rfind("\n"), trimmed.rfind(" "))
        if cut > len(trimmed) // 2:
            trimmed = trimmed[:cut]
    return trimmed.rstrip() + ellipsis


def _question_layout_units(prompt: str) -> int:
    try:
        rendered = delivery_mod.render_answer_message(
            prompt, "x", True, replace=True,
        )
        return _utf16_units(rendered)
    except Exception:
        return _utf16_units(prompt)


def _fitted_question(
    prompt: Any, show_question: bool,
    max_units: int = QUESTION_LAYOUT_MAX_UNITS,
) -> str:
    """Preserve the full question when it fits; trim only an oversized question."""
    text = str(prompt or "")
    if not show_question or not text:
        return text
    budget = max(80, int(max_units))
    if _question_layout_units(text) <= budget:
        return text
    current = _utf16_units(text)
    while current > 20:
        candidate = _trim_text(text, current)
        if _question_layout_units(candidate) <= budget:
            return candidate
        current = int(current * 0.75)
    return _trim_text(text, 40)


def _summary_units(text: str) -> list[str]:
    units: list[str] = []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if len(line) <= 240:
            units.append(line)
            continue
        parts = [
            part.strip()
            for part in re.split(r"(?<=[.!?؟۔])\s+", line)
            if part.strip()
        ]
        units.extend(parts or [line])
    return units


def _extractive_summary(text: str, max_chars: int) -> str:
    """Deterministic summary that keeps the main answer and key findings.

    Whole lines/sentences are selected (never a blind character slice). The
    first units carry the main answer, bullet/list lines are prioritized as
    findings, and original order is preserved.
    """
    units = _summary_units(text)
    if not units:
        return ""
    budget = max(40, int(max_chars))
    bullet_markers = ("- ", "• ", "* ", "1.", "2.", "3.", "4.", "5.",
                      "6.", "7.", "8.", "9.", "#")
    ranked: list[tuple[int, int, str]] = []
    for index, unit in enumerate(units):
        if index < 2:
            priority = 0
        elif unit.startswith(bullet_markers):
            priority = 1
        else:
            priority = 2
        ranked.append((priority, index, unit))
    chosen: list[tuple[int, str]] = []
    used = 0
    for _priority, index, unit in sorted(ranked, key=lambda item: (item[0], item[1])):
        separator = 1 if chosen else 0
        if used + len(unit) + separator <= budget:
            chosen.append((index, unit))
            used += len(unit) + separator
        elif not chosen:
            chosen.append((index, _trim_text(unit, budget)))
            used = budget
            break
        if used >= budget:
            break
    chosen.sort(key=lambda item: item[0])
    result = "\n".join(unit for _index, unit in chosen).strip()
    if len(chosen) < len(units) and _utf16_units(result) + 2 <= budget:
        result += "\n…"
    return result


def _make_provider_summarizer(engine: Any):
    if engine is None:
        return None
    manager = getattr(engine, "provider_manager", None)
    if manager is None:
        return None

    async def _summarize(text: str, target_chars: int, sources: Any) -> str:
        messages = [
            {
                "role": "system",
                "content": (
                    "You compress one AI answer so it fits one Telegram "
                    "message. Preserve the main answer and important "
                    "findings. Do not invent facts or add a separate source "
                    "list. Return only the compressed text."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Rewrite the answer below in at most "
                    f"{max(80, int(target_chars))} characters.\n\n{text}"
                ),
            },
        ]
        try:
            response = await asyncio.wait_for(
                manager.chat(messages), timeout=SUMMARIZER_TIMEOUT_S,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "[AI_INTERACTION] summary provider failed: %s",
                type(exc).__name__,
            )
            return ""
        if getattr(response, "success", False):
            return str(getattr(response, "text", "") or "").strip()
        return ""

    return _summarize


async def build_single_message_text(
    *,
    user_message: str,
    answer_text: str,
    sources: Any = (),
    show_question: bool = False,
    replace: bool = False,
    limit: int = SINGLE_MESSAGE_LIMIT,
    summarizer: Any = None,
) -> str:
    """Render an answer into ONE message within the Telegram limit.

    Preserves the exact Replace-mode RTL connector layout. Source records are
    intentionally not rendered in the Replace body: the stored Sources button
    and follow-up actions keep them available. When the complete text does not
    fit, it is summarized (provider first, deterministic extractive fallback
    second) so the main answer and important findings stay in the same
    message. Never splits into extra messages and never blindly truncates.
    """
    limit = max(600, int(limit or SINGLE_MESSAGE_LIMIT))
    answer = delivery_mod.strip_source_sections(str(answer_text or "")).strip()
    answer = answer or "Response delivered."
    show = True if replace else bool(show_question)
    question = _fitted_question(
        user_message, show,
        max_units=max(400, min(QUESTION_LAYOUT_MAX_UNITS, limit // 2)),
    )

    def render(raw: str) -> str:
        return delivery_mod.render_answer_message(
            question, raw, show, replace=replace,
        )

    try:
        overhead = max(0, _utf16_units(render("x")) - 1)
    except Exception:
        overhead = 0
    available = max(80, limit - overhead - 80)
    full_raw = answer
    try:
        rendered = render(full_raw)
    except Exception:
        rendered = ""
    if rendered and _utf16_units(rendered) <= limit:
        return rendered

    answer_budget = max(80, available - 20)
    if summarizer is not None:
        for factor in (1.0, 0.75, 0.55):
            target = max(80, int(answer_budget * factor))
            try:
                summary = await summarizer(answer, target, list(normalize_sources(sources)))
            except asyncio.CancelledError:
                raise
            except Exception:
                summary = ""
            summary = delivery_mod.strip_source_sections(str(summary or "")).strip()
            summary = _extractive_summary(summary, target) if summary else ""
            if not summary:
                continue
            candidate = summary
            try:
                rendered = render(candidate)
            except Exception:
                rendered = ""
            if rendered and _utf16_units(rendered) <= limit:
                return rendered

    budget = answer_budget
    while budget >= 60:
        summary = _extractive_summary(answer, budget)
        candidate = summary
        try:
            rendered = render(candidate)
        except Exception:
            rendered = ""
        if rendered and _utf16_units(rendered) <= limit:
            return rendered
        budget = int(budget * 0.75)

    for question_factor in (0.6, 0.35, 0.2):
        question = _fitted_question(
            user_message, show,
            max_units=max(80, int(QUESTION_LAYOUT_MAX_UNITS * question_factor)),
        )
        for candidate_budget in (max(80, available // 2), 160, 80, 40):
            summary = _extractive_summary(answer, candidate_budget)
            candidate = summary
            try:
                rendered = render(candidate)
            except Exception:
                rendered = ""
            if rendered and _utf16_units(rendered) <= limit:
                return rendered

    question = _fitted_question(user_message, show, max_units=120)
    fallback = _trim_text(" ".join(answer.split()), max(80, limit // 2))
    try:
        final = render(fallback)
        if _utf16_units(final) <= limit:
            return final
    except Exception:
        pass
    return _trim_text(fallback, limit)


# ── Prompt / view text ──────────────────────────────────────────────────────


def _prompt_excerpt(text: Any, limit: int = 1200) -> str:
    clean = " ".join(str(text or "").split())
    return clean[:limit]


def placeholder_text(prompt: str, status: str = "Working...") -> str:
    from backend.ai.tools.delivery import format_replace_status
    return format_replace_status(prompt, status)


def replace_panel_view(record: dict[str, Any]) -> tuple[str, list]:
    """The initial inline result for one Replace request.

    The keyboard is attached here and repeated explicitly on every Helper Bot
    edit: Telegram removes the inline keyboard from an inline-message edit
    that does not carry reply_markup. The three required controls are present
    from the first render through progress, final delivery and callbacks.
    """
    prompt = str(record.get("display_prompt") or record.get("prompt") or "")
    return placeholder_text(prompt, "Working..."), reply_answer_rows(record)


def _companion_body(prompt: str, mode_text: str = "") -> str:
    excerpt = _prompt_excerpt(prompt)
    mode_line = f"Mode · {mode_text}\n" if mode_text else ""
    return (
        f"**AI · Response**\n\n"
        f"{mode_line}"
        f"**Request**\n{excerpt}\n\n"
        f"{sym.STATE_COMPLETED} Answer delivered above."
    )


def companion_text(prompt: str, mode_text: str = "") -> str:
    return _styled_body(_companion_body(prompt, mode_text))[0]


def _current_dashboard_font() -> str:
    try:
        from backend.services import settings_service
        return str(settings_service.dashboard_font() or "default")
    except Exception:
        return "default"


def _styled_with_font(body: str, font_key: str) -> str:
    try:
        from backend.helper.font_style import apply_font
        return apply_font(body, font_key)
    except Exception:
        return body


def _derive_generated_companion(
    prompt: Any, companion: Any,
) -> tuple[str, str] | None:
    """Return ``(mode_text, font_key)`` when *companion* is a generated render."""
    if not isinstance(prompt, str) or not isinstance(companion, str) or not companion:
        return None
    font_key = _current_dashboard_font()
    seen: set[str] = set()
    for mode in chat_modes.MODES:
        mode_text = chat_modes.mode_label(mode)
        if mode_text in seen:
            continue
        seen.add(mode_text)
        body = _companion_body(prompt, mode_text)
        if _styled_with_font(body, font_key) == companion:
            return mode_text, font_key
    return None


def _reconstruct_companion(
    prompt: str, mode_text: Any, font_key: Any,
) -> str:
    label = _bounded_text(mode_text, 64)
    body = _companion_body(prompt, label)
    return _bounded_text(
        _styled_with_font(body, font_key if isinstance(font_key, str) else "default"),
        4096,
    )


# ── Buttons / views (used by both delivery and callbacks) ───────────────────


def _source_label(source: dict[str, Any]) -> str:
    title = " ".join(str(source.get("title") or "").split())
    label = title or _hostname(str(source.get("url") or ""))
    if len(label) > 42:
        label = label[:41].rstrip() + "…"
    return f"{sym.ICON_WEB} {label}"


def reply_answer_text(record: dict[str, Any]) -> str:
    if record.get("mode") != chat_modes.MODE_REPLACE:
        text = str(record.get("companion_text") or "")
        if text:
            return text
        return companion_text(str(record.get("prompt") or ""))
    chunks = record.get("rendered_chunks") or []
    if chunks:
        return str(chunks[0])
    return str(record.get("response_text") or "Response delivered.")


def reply_answer_rows(record: dict[str, Any]) -> list:
    from backend.helper import InlinePanelBuilder

    rid = str(record.get("id") or "")
    caps = _record_capabilities(record)
    builder = InlinePanelBuilder()
    primary: list[tuple[str, str]] = []
    if caps.get("sources"):
        primary.append(
            (sym.label(sym.ICON_WEB, "Sources"), f"action:ai_reply_sources:{rid}:0")
        )
    if caps.get("continue_search"):
        primary.append((
            sym.label(sym.OP_SEARCH, "Continue Search"),
            f"action:ai_reply_continue:{rid}",
        ))
    if caps.get("answer_is_wrong"):
        primary.append((
            sym.label(sym.STATE_WARNING, "Answer Is Wrong"),
            f"action:ai_reply_wrong:{rid}",
        ))
    if primary:
        builder.add_buttons(*primary)
    secondary: list[tuple[str, str]] = []
    if caps.get("chat_mode"):
        secondary.append((
            sym.label(sym.OP_CHAT, "Chat mode"),
            f"action:ai_reply_view:{rid}:modes",
        ))
    if caps.get("dismiss"):
        secondary.append((
            sym.label(sym.OP_CLOSE, "Dismiss"),
            f"action:ai_reply_close:{rid}",
        ))
    if secondary:
        builder.add_buttons(*secondary)
    return builder.build()


def reply_mode_view(record: dict[str, Any], notice: str = "") -> tuple[str, list]:
    from backend.helper import InlinePanelBuilder

    rid = str(record.get("id") or "")
    chat_id = _safe_int(record.get("chat_id"))
    info = chat_modes.resolve_cached(chat_id)
    lines = [
        "**Chat interaction mode**",
        "",
        f"Chat: `{chat_id}`",
        f"Auto-delete timer: {chat_modes.timer_state_label(info.get('timer_state'), info.get('timer_period'))}",
        f"Effective: {chat_modes.mode_label(info['mode'], long=True)}",
        "",
        "_Automatic rule: an active auto-delete timer uses Default/Edit; a disabled timer uses Replace; an unknown timer falls back to Default/Edit._",
        "_This chat resolves its mode automatically. The current response keeps its snapshot._",
    ]
    if notice:
        lines.insert(0, f"{notice}\n")
    builder = InlinePanelBuilder()
    builder.add_row(
        sym.label(sym.OP_BACK, "Back to answer"),
        f"action:ai_reply_view:{rid}:answer",
    )
    body = _styled_body("\n".join(lines))[0]
    return body, builder.build()


def reply_sources_view(record: dict[str, Any], page: int = 0) -> tuple[str, list]:
    from backend.helper import InlinePanelBuilder

    rid = str(record.get("id") or "")
    sources = record.get("sources") or []
    page_size = 8
    total = len(sources)
    pages = max(1, (total + page_size - 1) // page_size)
    page = max(0, min(page, pages - 1))
    start = page * page_size
    lines = [
        "**Sources**",
        "",
        f"Stored source records: {total}",
    ]
    builder = InlinePanelBuilder()
    if not sources:
        lines.append("_No source records for this response._")
    for source in sources[start:start + page_size]:
        builder.add_url(_source_label(source), str(source["url"]))
    if pages > 1:
        nav = []
        if page > 0:
            nav.append((
                sym.label(sym.OP_PREV, "Prev"),
                f"action:ai_reply_sources:{rid}:{page - 1}",
            ))
        nav.append((f"{page + 1}/{pages}", f"action:ai_reply_sources:{rid}:{page}"))
        if page < pages - 1:
            nav.append((
                sym.label(sym.OP_NEXT, "Next"),
                f"action:ai_reply_sources:{rid}:{page + 1}",
            ))
        builder.add_buttons(*nav)
    builder.add_row(
        sym.label(sym.OP_BACK, "Back to answer"),
        f"action:ai_reply_view:{rid}:answer",
    )
    builder.add_row(
        sym.label(sym.OP_CLOSE, "Dismiss"),
        f"action:ai_reply_close:{rid}",
    )
    body = _styled_body("\n".join(lines))[0]
    return body, builder.build()


# ── Replace / Helper Panel lifecycle ────────────────────────────────────────


async def _attach_helper_session(
    chat_id: int, message_id: int, request_id: str, owner_id: int,
) -> None:
    try:
        from backend.helper.lifecycle import get_lifecycle
        await get_lifecycle().attach_external_session(
            chat_id, message_id, panel_type="ai_reply",
            extra=request_id, owner_id=owner_id,
        )
    except Exception as exc:  # noqa: BLE001
        _log_stage_failure(request_id, "session_attach", exc, chat_id=chat_id, msg_id=message_id)


async def _detach_helper_session(chat_id: int, message_id: int) -> None:
    try:
        from backend.helper.lifecycle import get_lifecycle
        await get_lifecycle().detach_session(chat_id, message_id)
    except Exception:
        pass


class ReplaceRequestHandle:
    """One Replace-mode request bound to exact chat/message coordinates."""

    def __init__(self, record: dict[str, Any], client: Any = None) -> None:
        self.record = record
        self._client = client
        self.request_id = str(record["id"])
        self.owner_id = _safe_int(record.get("owner_id"))
        self.chat_id = _safe_int(record.get("chat_id"))
        self.message_id = _safe_int(record.get("message_id"))
        self.prompt = str(record.get("prompt") or "")
        self.display_prompt = str(
            record.get("display_prompt") or record.get("prompt") or ""
        )
        self.helper_chat_id = _safe_int(record.get("helper_chat_id")) or self.chat_id
        self.helper_message_ids: list[int] = []
        for item in record.get("helper_message_ids") or []:
            mid = _safe_int(item)
            if mid > 0 and mid != self.message_id and mid not in self.helper_message_ids:
                self.helper_message_ids.append(mid)
        final_id = _safe_int(record.get("final_message_id"))
        self.final_message_id = (
            final_id if final_id > 0 and final_id != self.message_id else 0
        )
        self.helper_message_id = (
            self.final_message_id
            or (self.helper_message_ids[0] if self.helper_message_ids else 0)
        )
        self.placeholder_chat_id = self.helper_chat_id
        self.placeholder_message_id = (
            self.helper_message_ids[0] if self.helper_message_ids else 0
        )
        self.inline_message_id = _normalize_inline_message_id(
            record.get("inline_message_id")
        )
        self.inline_edit_id = _unpack_inline_id(self.inline_message_id)
        self.original_deleted = False

    async def status(self, status: str) -> None:
        if not self.helper_message_id or self.inline_edit_id is None:
            return
        text = placeholder_text(self.display_prompt, status or "Working...")
        record = await get_request(self.request_id) or dict(self.record)
        await _edit_inline_message(
            self.inline_edit_id, text,
            rows=reply_answer_rows(record),
            request_id=self.request_id, stage="status_edit",
        )

    async def _deliver_texts(
        self,
        chunks: list[str],
        sources: list[dict[str, str]],
        *,
        final_status: str,
        event: Any,
        client: Any,
        fallback_text: str | None = None,
        capabilities: dict[str, bool] | None = None,
    ) -> delivery_mod.DeliveryResult:
        """Edit the SAME Working inline message in place into the final text.

        Replace always delivers exactly ONE message: the complete answer plus
        source references already fitted/summarized by the caller. The Helper
        Bot is the editor of its own via-bot inline message (addressed by the
        captured InputBotInlineMessageID). There is no chunk loop, no self
        client edit attempt and no separate final message on failure.
        """
        text = chunks[0] if chunks else (fallback_text or "Response delivered.")
        record_for_buttons = await get_request(self.request_id) or dict(self.record)
        record_for_buttons["sources"] = sources
        record_for_buttons["rendered_chunks"] = [text]
        record_for_buttons["mode"] = chat_modes.MODE_REPLACE
        if capabilities is not None:
            record_for_buttons["capabilities"] = dict(capabilities)
        final_caps = (
            dict(capabilities) if capabilities is not None
            else record_for_buttons.get("capabilities")
        )
        answer_fields = {
            "sources": sources,
            "rendered_chunks": [text],
            "response_text": text,
            "capabilities": final_caps,
        }
        await update_request(
            self.request_id,
            status="delivering",
            original_deleted=self.original_deleted,
            answer_message_id=self.helper_message_id,
            **answer_fields,
        )
        helper_chat = self.helper_chat_id or self.chat_id
        helper_id = self.helper_message_id
        rows = reply_answer_rows(record_for_buttons)
        if helper_id:
            # The one Helper-inline message created by the handoff is the
            # interaction surface for progress, final response and callbacks.
            await _attach_helper_session(
                helper_chat, helper_id, self.request_id, self.owner_id,
            )
        edited = False
        if helper_id:
            edited = await _edit_inline_message(
                self.inline_edit_id, text, rows=rows,
                request_id=self.request_id,
                stage=(
                    "final_panel_edit" if final_status == "completed"
                    else "failure_panel_edit"
                ),
            )
        if edited:
            self.helper_chat_id = helper_chat
            self.helper_message_id = helper_id
            self.final_message_id = helper_id
            if helper_id not in self.helper_message_ids:
                self.helper_message_ids.insert(0, helper_id)
            await update_request(
                self.request_id,
                status=final_status,
                helper_chat_id=self.helper_chat_id,
                helper_message_ids=self.helper_message_ids,
                final_message_id=self.final_message_id,
                answer_message_id=self.final_message_id,
                original_deleted=self.original_deleted,
                closed=False,
                **answer_fields,
            )
            return delivery_mod.DeliveryResult(
                True, 1, 1, message_ids=(helper_id,),
            )
        # The answer stays stored in the request registry and the Working
        # inline message keeps its keyboard: any callback on it edits through
        # the Helper Bot's inline callback path and can show the saved answer.
        # No separate final message is sent silently on failure.
        await update_request(
            self.request_id,
            status="failed",
            helper_chat_id=helper_chat,
            helper_message_ids=self.helper_message_ids,
            final_message_id=0,
            answer_message_id=0,
            original_deleted=self.original_deleted,
            closed=False,
            **answer_fields,
        )
        return delivery_mod.DeliveryResult(
            False, 0, 1,
            "The inline answer could not be edited; the answer is kept in the request registry.",
        )

    async def deliver_success(
        self,
        *,
        user_message: str,
        response_text: str,
        result: Any = None,
        event: Any = None,
        client: Any = None,
        engine: Any = None,
    ) -> delivery_mod.DeliveryResult:
        sources = extract_sources(result)
        prompt = self.display_prompt or self.prompt
        try:
            final_text = await build_single_message_text(
                user_message=prompt,
                answer_text=str(response_text),
                sources=sources,
                show_question=bool(self.record.get("show_question")),
                replace=True,
                limit=SINGLE_MESSAGE_LIMIT,
                summarizer=_make_provider_summarizer(engine),
            )
        except Exception as exc:  # noqa: BLE001 — response must still reach owner
            logger.warning(
                "[AI_INTERACTION] answer render fallback: %s", type(exc).__name__
            )
            final_text = _trim_text(str(response_text), SINGLE_MESSAGE_LIMIT)
        capabilities = interaction_capabilities(
            result, sources=sources, mode=chat_modes.MODE_REPLACE,
        )
        return await self._deliver_texts(
            [final_text], sources, final_status="completed", event=event, client=client,
            fallback_text=final_text, capabilities=capabilities,
        )

    async def deliver_failure(
        self,
        *,
        notice_text: str,
        result: Any = None,
        event: Any = None,
        client: Any = None,
    ) -> delivery_mod.DeliveryResult:
        sources = extract_sources(result)
        notice = _trim_text(str(notice_text), SINGLE_MESSAGE_LIMIT)
        capabilities = interaction_capabilities(
            result, sources=sources, mode=chat_modes.MODE_REPLACE,
        )
        return await self._deliver_texts(
            [notice], sources, final_status="failed",
            event=event, client=client, fallback_text=notice,
            capabilities=capabilities,
        )

    async def dismiss(self) -> bool:
        record = await get_request(self.request_id)
        if record is None:
            return False
        if record.get("closed"):
            return True
        ids = list(record.get("helper_message_ids") or [])
        if not ids:
            ids = [self.helper_message_id] if self.helper_message_id else []
        deleted = await _delete_panel_messages(
            record, self.helper_chat_id, ids,
            request_id=self.request_id, stage="dismiss_delete",
            client=self._client,
        )
        if not deleted:
            return False
        for msg_id in ids:
            await _detach_helper_session(self.helper_chat_id, msg_id)
        await update_request(self.request_id, closed=True, status="closed")
        return True

    async def finish_silent(self) -> None:
        ids = list(self.helper_message_ids) or (
            [self.helper_message_id] if self.helper_message_id else []
        )
        if ids:
            await _delete_panel_messages(
                self.record, self.helper_chat_id, ids,
                request_id=self.request_id, stage="silent_delete",
                client=self._client,
            )
            for msg_id in ids:
                await _detach_helper_session(self.helper_chat_id, msg_id)
        await update_request(
            self.request_id, closed=True, status="completed",
            original_deleted=self.original_deleted,
        )


async def begin_replace_request(
    *,
    owner_id: int,
    chat_id: int,
    message_id: int,
    prompt: str,
    display_prompt: str,
    show_question: bool,
    event: Any,
    client: Any,
) -> ReplaceRequestHandle | None:
    """Send the Helper placeholder and persist the handoff before deletion.

    The pending record is visible in memory to the inline builder, but only
    one durable write is made after the Helper panel exists. The original is
    never deleted unless the handoff write succeeds; a failed write removes
    the panel and keeps the original. Returns ``None`` so the caller falls
    back to Edit mode.
    """
    client_ref = client if client is not None else getattr(event, "client", None)
    _remember_self_client(client_ref)
    record, error = await _prepare_replace_request(
        owner_id=owner_id,
        chat_id=chat_id,
        message_id=message_id,
        mode=chat_modes.MODE_REPLACE,
        prompt=prompt,
        display_prompt=display_prompt,
        show_question=show_question,
        capabilities=optimistic_capabilities(),
    )
    if record is None:
        logger.warning(
            "[AI_INTERACTION] request=- stage=replace_register "
            "failed exc=RegistrationRefused reason=%s", error,
        )
        return None
    handle = ReplaceRequestHandle(record, client=client_ref)
    sent_chat, sent_id, packed_inline_id = await _send_inline_replace_panel(
        client_ref, handle.chat_id, record["id"], handle.message_id,
        owner_id=record["owner_id"],
    )
    if not sent_id:
        logger.warning(
            "[AI_INTERACTION] request=%s stage=inline_panel "
            "failed exc=InlineIdentityUnavailable; original kept",
            record["id"],
        )
        await _discard_pending_request(
            record["id"], failure_fields={"status": "failed"},
        )
        return None
    handle.helper_chat_id = sent_chat
    handle.helper_message_id = sent_id
    handle.helper_message_ids = [sent_id]
    handle.inline_message_id = packed_inline_id
    handle.inline_edit_id = _unpack_inline_id(packed_inline_id)
    handle.placeholder_chat_id = handle.helper_chat_id
    handle.placeholder_message_id = handle.helper_message_id
    persisted = await _persist_pending_request(
        record["id"],
        status="helper_sent",
        helper_chat_id=handle.helper_chat_id,
        helper_message_ids=handle.helper_message_ids,
        inline_message_id=handle.inline_message_id,
        answer_message_id=handle.helper_message_id,
    )
    if not persisted:
        # Never delete the original when the inline handoff is not recorded.
        logger.warning(
            "[AI_INTERACTION] request=%s stage=handoff_persist "
            "failed exc=WriteRefused; original kept",
            record["id"],
        )
        await _delete_self_messages(
            handle.helper_chat_id, handle.helper_message_ids,
            request_id=record["id"], stage="handoff_cleanup",
            client=client_ref,
        )
        await _discard_pending_request(
            record["id"], failure_fields={"status": "failed"},
        )
        return None
    await _attach_helper_session(
        handle.helper_chat_id, handle.helper_message_id,
        handle.request_id, handle.owner_id,
    )
    logger.info(
        "[AI_INTERACTION] request=%s stage=helper_handoff ok chat=%s "
        "helper_msg=%s inline_msg=%s user_msg=%s",
        record["id"], handle.helper_chat_id, handle.helper_message_id,
        _inline_message_number(handle.inline_edit_id), handle.message_id,
    )
    handle.original_deleted = await _delete_original(
        client, event, handle.chat_id, handle.message_id,
        request_id=handle.request_id,
    )
    # The handoff above is already durable. `original_deleted` has no reader
    # of its own and is written by the next required checkpoint (delivery or
    # finish), so a status-only document write here would be redundant.
    return handle


async def attach_edit_interaction(
    *,
    owner_id: int,
    chat_id: int,
    message_id: int,
    prompt: str,
    display_prompt: str,
    show_question: bool,
    result: Any = None,
    sources: Any = None,
    response_text: str = "",
    answer_message_id: int = 0,
    client: Any = None,
) -> dict[str, Any] | None:
    """Attach the shared interaction keyboard to a Default/Edit answer.

    Default/Edit edits the owner's own message in place (with the compact
    source block). Because inline keyboards must be Helper-Bot owned, the
    shared interaction controls live on a Helper companion bound to the same
    request/session. Failure to create the companion never affects the answer
    that was already delivered.
    """
    if _helper_client() is None:
        return None
    _remember_self_client(client)
    source_list = (
        normalize_sources(sources) if sources is not None
        else extract_sources(result)
    )
    capabilities = interaction_capabilities(
        result, sources=source_list, mode=chat_modes.MODE_EDIT,
    )
    info = chat_modes.resolve_cached(chat_id)
    body = companion_text(prompt, chat_modes.mode_label(info["mode"]))
    record, error = await register_request(
        owner_id=owner_id,
        chat_id=chat_id,
        message_id=message_id,
        mode=chat_modes.MODE_EDIT,
        prompt=prompt,
        display_prompt=display_prompt,
        show_question=show_question,
        capabilities=capabilities,
        initial={
            "status": "edit_ready",
            "sources": source_list,
            "companion_text": body,
            "rendered_chunks": [body],
            "response_text": _bounded_text(response_text, MAX_RESPONSE_CHARS),
            "answer_message_id": _safe_int(answer_message_id) or _safe_int(message_id),
        },
    )
    if record is None:
        logger.warning("[AI_INTERACTION] edit interaction skipped: %s", error)
        return None
    updated = await get_request(record["id"]) or record
    rows = reply_answer_rows(updated)
    sent = await _send_helper_message(
        chat_id, body, rows,
        request_id=record["id"], stage="edit_interaction_send",
        forbidden_message_id=message_id,
    )
    msg_chat, msg_id = _sent_helper_coords(sent, chat_id, message_id)
    if not msg_id:
        await update_request(record["id"], status="failed", closed=True)
        return None
    await _attach_helper_session(msg_chat, msg_id, record["id"], owner_id)
    await update_request(
        record["id"],
        status="completed",
        helper_chat_id=msg_chat,
        helper_message_ids=[msg_id],
        final_message_id=msg_id,
        answer_message_id=_safe_int(answer_message_id) or _safe_int(message_id),
    )
    return {
        "request_id": record["id"],
        "chat_id": msg_chat,
        "message_id": msg_id,
    }


async def _edit_reply_message(
    event: Any, chat_id: int, message_id: int, text: str,
    rows: list | None, *, request_id: str, stage: str,
    record: Any = None,
) -> bool:
    """Paint one callback view through the event when it carries an inline id.

    The callback event is the existing Helper Bot edit path: for an inline-sent
    Replace message it targets the inline message identifier, and for a
    Helper-Bot sent Default/Edit companion it edits that bot-owned message.
    Direct callers without an event edit Replace's inline message or the
    Default/Edit companion through the Helper Bot with the view's own
    keyboard. Callback views keep their intentional keyboard changes.
    """
    if event is not None and hasattr(event, "edit"):
        from backend.helper.panels import _safe_edit
        link_preview = None
        if isinstance(record, dict) and record.get("mode") == chat_modes.MODE_REPLACE:
            link_preview = False
        return await _safe_edit(
            event, text, rows or [], chat_id, message_id,
            link_preview=link_preview,
        )
    mode = record.get("mode") if isinstance(record, dict) else None
    if mode == chat_modes.MODE_REPLACE:
        inline_id = _unpack_inline_id(
            record.get("inline_message_id") if isinstance(record, dict) else ""
        )
        return await _edit_inline_message(
            inline_id, text, rows=rows or [],
            request_id=request_id, stage=stage,
        )
    return await _edit_helper_message(
        chat_id, message_id, text, rows,
        request_id=request_id, stage=stage,
    )


async def _remember_callback_inline_id(
    request_id: str, record: dict[str, Any], event: Any, message_id: int,
) -> dict[str, Any]:
    """Persist the inline id carried by a Helper callback for this message."""
    if record.get("mode") != chat_modes.MODE_REPLACE or event is None:
        return record
    from backend.helper import inline_engine
    from backend.helper.panel_edit import inline_message_id_from_event
    inline_obj = inline_message_id_from_event(event)
    if inline_obj is None:
        return record
    packed = _normalize_inline_message_id(
        inline_engine.pack_inline_message_id(inline_obj)
    )
    if not packed:
        return record
    actual = _inline_message_number(inline_obj)
    expected = _safe_int(record.get("final_message_id")) or _safe_int(message_id)
    if actual <= 0 or (expected and actual != expected):
        logger.warning(
            "[AI_INTERACTION] request=%s stage=callback_inline_id failed "
            "exc=InlineMessageIdMismatch expected_msg=%s inline_msg=%s",
            request_id or "-", expected, actual,
        )
        return record
    if record.get("inline_message_id") == packed:
        return record
    if await update_request(request_id, inline_message_id=packed):
        updated = dict(record)
        updated["inline_message_id"] = packed
        return updated
    return record


async def edit_reply_view(
    request_id: str, chat_id: int, message_id: int, view: str, page: int = 0,
    *, event: Any = None,
) -> bool:
    """Render one validated Helper reply view in place (idempotent)."""
    record = await get_request(request_id)
    if record is None or record.get("closed"):
        return False
    if not _record_allowed(record, chat_id, message_id):
        return False
    record = await _remember_callback_inline_id(
        request_id, record, event, message_id,
    )
    if view == "modes":
        try:
            client = None
            try:
                from backend.helper import inline_engine
                client = inline_engine.get_self_client()
            except Exception:
                client = None
            if client is None:
                client = getattr(event, "client", None) if event is not None else None
            if client is None:
                client = _self_client()
            await chat_modes.resolve_mode(
                record.get("chat_id") or chat_id, client=client,
            )
        except Exception as exc:  # noqa: BLE001 — view never breaks on detection
            logger.warning(
                "[AI_INTERACTION] request=%s mode view refresh failed: %s",
                request_id or "-", type(exc).__name__,
            )
        text, rows = reply_mode_view(record)
    elif view == "sources":
        text, rows = reply_sources_view(record, page)
    else:
        text = reply_answer_text(record)
        rows = reply_answer_rows(record)
    return await _edit_reply_message(
        event, chat_id, message_id, text, rows,
        request_id=request_id, stage="callback_view_edit", record=record,
    )


async def close_reply_request(
    request_id: str, chat_id: int, message_id: int,
    *, event: Any = None,
) -> tuple[bool, str]:
    """Dismiss one helper response; duplicate calls are safe no-ops."""
    record = await get_request(request_id)
    if record is None:
        return False, "This response is no longer available."
    if not _record_allowed(record, chat_id, message_id):
        return False, "This action does not belong to this chat."
    if record.get("closed"):
        return True, "Already dismissed."
    ids = list(record.get("helper_message_ids") or [])
    if not ids and message_id:
        ids = [message_id]
    target_chat = _safe_int(record.get("helper_chat_id")) or chat_id
    deleted = await _delete_panel_messages(
        record, target_chat, ids,
        request_id=request_id, stage="callback_dismiss_delete",
    )
    if not deleted:
        return False, "Could not dismiss the Helper message."
    for msg_id in ids:
        await _detach_helper_session(target_chat, msg_id)
    await update_request(request_id, closed=True, status="closed")
    return True, "Dismissed."


_FOLLOWUP_ACTIONS: dict[str, dict[str, str]] = {
    "continue_search": {
        "progress": "Searching for more sources...",
        "failure_note": "Search continuation failed — the previous answer is unchanged.",
    },
    "answer_is_wrong": {
        "progress": "Re-checking the answer...",
        "failure_note": "Correction failed — the previous answer is unchanged.",
    },
}


def _followup_action_spec(action: str) -> dict[str, str]:
    return _FOLLOWUP_ACTIONS.get(action) or _FOLLOWUP_ACTIONS["continue_search"]


def _followup_prompt(record: dict[str, Any], action: str) -> str:
    prompt = str(record.get("prompt") or "")[:3000]
    previous = str(record.get("response_text") or "").strip()
    if not previous:
        previous = reply_answer_text(record)
    previous = previous[:3000]
    sources = normalize_sources(record.get("sources") or [])
    source_lines = [
        f"- {item['title']}: {item['url']}" for item in sources[:8]
    ]
    source_block = "\n".join(source_lines)[:1500] or "None stored."
    if action == "answer_is_wrong":
        instruction = (
            "The owner marked the previous answer as WRONG. Re-check it carefully "
            "using the original request, the previous answer, and the stored source "
            "context. Verify the claims with reliable sources, correct any mistakes, "
            "and return one complete corrected answer with the source URLs you used."
        )
    else:
        instruction = (
            "Continue the research for the original request below. Use the previous "
            "answer and the stored source context. Search for additional reliable "
            "sources, add important details that were missed, correct anything "
            "unsupported, and return one complete updated answer with the source URLs "
            "you used."
        )
    return (
        f"{instruction}\n\n"
        f"Original request:\n{prompt}\n\n"
        f"Previous answer:\n{previous}\n\n"
        f"Stored source context:\n{source_block}"
    )


async def _edit_followup_message(
    event: Any, chat_id: int, message_id: int, text: str,
    rows: list | None, *, request_id: str, record: Any, stage: str,
    entities: tuple[Any, ...] = (),
) -> bool:
    """Edit the ANSWER surface of a follow-up on the path that owns it.

    Replace edits the Helper-Bot inline message in place. Default/Edit edits
    the owner's answer message through the self client, so the Helper-owned
    companion keeps its keyboard untouched.
    """
    mode = record.get("mode") if isinstance(record, dict) else None
    if mode == chat_modes.MODE_REPLACE:
        inline_id = _unpack_inline_id(
            record.get("inline_message_id") if isinstance(record, dict) else ""
        )
        if inline_id is not None:
            return await _edit_inline_message(
                inline_id, text, rows=rows or [],
                request_id=request_id, stage=stage,
            )
        if event is not None and hasattr(event, "edit"):
            from backend.helper.panels import _safe_edit
            return await _safe_edit(
                event, text, rows or [], chat_id, message_id,
                link_preview=False,
            )
        return False
    target_chat = (
        _safe_int(record.get("chat_id")) or _safe_int(chat_id)
        if isinstance(record, dict) else _safe_int(chat_id)
    )
    target_msg = (
        _safe_int(record.get("answer_message_id"))
        or _safe_int(record.get("message_id"))
        or _safe_int(message_id)
        if isinstance(record, dict) else _safe_int(message_id)
    )
    client = _self_client()
    if client is None or not target_chat or not target_msg:
        if event is not None and hasattr(event, "edit"):
            from backend.helper.panels import _safe_edit
            return await _safe_edit(event, text, rows or [], chat_id, message_id)
        return False
    try:
        edit_kwargs: dict[str, Any] = {"link_preview": False}
        if entities:
            edit_kwargs["formatting_entities"] = list(entities)
        await _rpc(
            client.edit_message(
                target_chat, target_msg, text, **edit_kwargs,
            ),
            label="ai_interaction.answer_edit",
        )
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        if "not modified" in str(exc).lower():
            return True
        _log_stage_failure(
            request_id, stage, exc, chat_id=target_chat, msg_id=target_msg,
        )
        return False


def _followup_notice_record(
    record: dict[str, Any] | None, request_id: str, chat_id: int,
) -> dict[str, Any]:
    if isinstance(record, dict) and record.get("id") == request_id:
        return record
    return {
        "id": request_id,
        "chat_id": _safe_int(chat_id),
        "mode": chat_modes.MODE_REPLACE,
        "sources": [],
        "rendered_chunks": [],
        "capabilities": {
            "sources": False,
            "continue_search": False,
            "answer_is_wrong": False,
            "chat_mode": False,
            "dismiss": False,
        },
    }


def _stored_answer_text(record: dict[str, Any]) -> str:
    text = str(record.get("response_text") or "").strip()
    if text:
        return text
    chunks = record.get("rendered_chunks") or []
    if chunks:
        return str(chunks[0])
    return reply_answer_text(record)


async def _show_followup_expired(
    request_id: str, chat_id: int, message_id: int,
    *, action: str, event: Any = None, reason: str = "not_found",
) -> bool:
    logger.warning(
        "[AI_INTERACTION] request=%s stage=followup_expired action=%s "
        "reason=%s chat=%s msg=%s",
        request_id or "-", action, reason,
        _safe_int(chat_id), _safe_int(message_id),
    )
    existing = await get_request(request_id)
    base = _followup_notice_record(existing, request_id, chat_id)
    text = _styled_body(
        f"{sym.STATE_FAILED} This response is no longer available. "
        "Send the question again."
    )[0]
    if base.get("mode") == chat_modes.MODE_EDIT and existing is not None:
        return await _edit_reply_message(
            event, chat_id, message_id, text, reply_answer_rows(base),
            request_id=request_id, record=base, stage="followup_expired_edit",
        )
    return await _edit_followup_message(
        event, chat_id, message_id, text, reply_answer_rows(base),
        request_id=request_id, record=base, stage="followup_expired_edit",
    )


async def _restore_followup_answer(
    record: dict[str, Any], chat_id: int, message_id: int,
    request_id: str, *, action: str, event: Any = None,
    note: str | None = None, stage: str | None = None,
) -> None:
    spec = _followup_action_spec(action)
    label = note or spec["failure_note"]
    text = f"{_stored_answer_text(record)}\n\n_{sym.STATE_FAILED} {label}_"
    await _edit_followup_message(
        event, chat_id, message_id, text, reply_answer_rows(record),
        request_id=request_id, record=record,
        stage=stage or f"followup_restore_{action}",
    )


def _log_followup_result_failure(
    request_id: str, action: str, result: Any,
) -> None:
    metadata = getattr(result, "metadata", None) if result is not None else None
    if not isinstance(metadata, dict):
        metadata = {}
    failure_type = _bounded_text(str(metadata.get("failure_type") or ""), 64)
    finish_state = _bounded_text(str(metadata.get("finish_state") or ""), 64)
    logger.warning(
        "[AI_INTERACTION] request=%s stage=followup_engine action=%s "
        "failed exc=EngineFailure failure_type=%s finish_state=%s",
        request_id, action, failure_type or "-", finish_state or "-",
    )


async def _render_edit_followup_text(
    *,
    record: dict[str, Any],
    display_prompt: str,
    response_text: str,
    sources: list[dict[str, str]],
    engine: Any,
) -> tuple[str, tuple[Any, ...]]:
    """Render a Default/Edit follow-up with its compact clickable source block."""
    show_question = bool(record.get("show_question"))
    text = await build_single_message_text(
        user_message=display_prompt,
        answer_text=response_text,
        sources=sources,
        show_question=show_question,
        replace=False,
        limit=SINGLE_MESSAGE_LIMIT,
        summarizer=_make_provider_summarizer(engine),
    )
    source_items = delivery_mod._compact_source_links(sources)
    if not source_items:
        return text, ()
    from backend.ai.context.provenance import strip_ai_provenance_marker
    base = strip_ai_provenance_marker(text)
    appended = delivery_mod._append_source_block(
        [base],
        user_message=display_prompt,
        show_question=show_question,
        response_text=response_text,
        items=source_items,
    )
    if len(appended) != 1:
        return text, ()
    final_text = appended[0]
    return final_text, delivery_mod._source_link_entities(final_text, source_items)


async def _execute_reply_followup(
    record: dict[str, Any], request_id: str, chat_id: int, message_id: int,
    action: str, engine: Any, event: Any = None,
) -> bool:
    spec = _followup_action_spec(action)
    prompt = str(record.get("prompt") or "")
    display_prompt = str(record.get("display_prompt") or prompt)
    last_status = ""

    async def _status(status: str) -> None:
        nonlocal last_status
        label = " ".join(str(status or "").split())[:160] or spec["progress"]
        if label == last_status:
            return
        last_status = label
        if record.get("mode") == chat_modes.MODE_REPLACE:
            status_text = placeholder_text(display_prompt, label)
        else:
            status_text = delivery_mod.format_status(
                display_prompt, label, bool(record.get("show_question")),
            )
        edited = await _edit_followup_message(
            event, chat_id, message_id, status_text,
            reply_answer_rows(record), request_id=request_id,
            record=record, stage="followup_progress_edit",
        )
        if not edited:
            logger.warning(
                "[AI_INTERACTION] request=%s stage=followup_progress_edit "
                "action=%s failed exc=EditRefused",
                request_id, action,
            )

    await _status(spec["progress"])

    try:
        from backend.ai.conversation.context_builder import ReplyContext
        from backend.ai.session.request import AIRequest
        from backend.bot.handlers import ai_unified

        timeout_s = float(
            getattr(ai_unified, "_AI_EXECUTE_TIMEOUT", 240.0) or 240.0
        )
        request = AIRequest(
            session_id=ai_unified._conversation_session_id(
                _safe_int(record.get("owner_id")),
                _safe_int(record.get("chat_id")) or _safe_int(chat_id),
            ),
            user_message=_followup_prompt(record, action),
            owner_id=_safe_int(record.get("owner_id")),
            chat_id=_safe_int(record.get("chat_id")) or _safe_int(chat_id),
            message_id=_safe_int(record.get("message_id")),
            reply_context=ReplyContext(),
            timezone=getattr(ai_unified, "_tz_str", "UTC") or "UTC",
            request_id=_new_request_id(),
            timeout_s=timeout_s,
            metadata={
                "interaction_followup": action,
                "interaction_request_id": request_id,
            },
        )
        await ai_unified._restore_config(request.owner_id)
        sem = ai_unified._get_concurrency_semaphore()
        try:
            await asyncio.wait_for(
                sem.acquire(),
                timeout=float(getattr(ai_unified, "_AI_TIMEOUT", 60.0) or 60.0),
            )
        except asyncio.TimeoutError as exc:
            _log_stage_failure(
                request_id, "followup_concurrency", exc, action=action,
            )
            await _restore_followup_answer(
                record, chat_id, message_id, request_id,
                action=action, event=event,
            )
            return False
        try:
            result = await asyncio.wait_for(
                engine.execute(request, status_callback=_status),
                timeout=request.timeout_s,
            )
        finally:
            sem.release()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — previous answer must survive
        _log_stage_failure(
            request_id, f"followup_{action}", exc, action=action,
        )
        await _restore_followup_answer(
            record, chat_id, message_id, request_id,
            action=action, event=event,
        )
        return False

    response_text = str(getattr(result, "response", "") or "").strip()
    if not getattr(result, "success", False) or not response_text:
        _log_followup_result_failure(request_id, action, result)
        await _restore_followup_answer(
            record, chat_id, message_id, request_id,
            action=action, event=event,
        )
        return False

    merged_sources = normalize_sources(
        list(record.get("sources") or []) + extract_sources(result)
    )
    final_entities: tuple[Any, ...] = ()
    try:
        if record.get("mode") == chat_modes.MODE_REPLACE:
            final_text = await build_single_message_text(
                user_message=display_prompt,
                answer_text=response_text,
                sources=merged_sources,
                show_question=bool(record.get("show_question")),
                replace=True,
                limit=SINGLE_MESSAGE_LIMIT,
                summarizer=_make_provider_summarizer(engine),
            )
        else:
            final_text, final_entities = await _render_edit_followup_text(
                record=record,
                display_prompt=display_prompt,
                response_text=response_text,
                sources=merged_sources,
                engine=engine,
            )
    except Exception as exc:  # noqa: BLE001 — answer must still be shown
        _log_stage_failure(
            request_id, f"followup_render_{action}", exc, action=action,
        )
        final_text = _trim_text(str(response_text), SINGLE_MESSAGE_LIMIT)

    fields: dict[str, Any] = {
        "status": "completed",
        "sources": merged_sources,
        "rendered_chunks": [final_text],
        "response_text": response_text,
        "capabilities": _merge_capabilities(
            record, result, sources=merged_sources,
        ),
    }
    saved = await update_request(request_id, **fields)
    if not saved:
        logger.warning(
            "[AI_INTERACTION] request=%s stage=followup_persist "
            "action=%s failed exc=WriteRefused",
            request_id, action,
        )
        await _restore_followup_answer(
            record, chat_id, message_id, request_id,
            action=action, event=event,
            note="Could not save the updated answer — the previous answer is unchanged.",
        )
        return False
    updated = await get_request(request_id) or {**record, **fields}
    final_ok = await _edit_followup_message(
        event, chat_id, message_id, final_text,
        reply_answer_rows(updated), request_id=request_id,
        record=updated, stage=f"followup_final_edit_{action}",
        entities=final_entities,
    )
    if not final_ok:
        logger.warning(
            "[AI_INTERACTION] request=%s stage=followup_final_edit "
            "action=%s failed exc=EditRefused",
            request_id, action,
        )
        await update_request(request_id, status="failed")
        return False
    return True


async def _reply_followup(
    request_id: str, chat_id: int, message_id: int,
    *, action: str, event: Any = None, engine: Any = None,
    background: bool = False,
) -> bool:
    if not _valid_request_id(request_id):
        return await _show_followup_expired(
            request_id, chat_id, message_id,
            action=action, event=event, reason="invalid_request",
        )
    record = await get_request(request_id)
    if record is None:
        return await _show_followup_expired(
            request_id, chat_id, message_id,
            action=action, event=event, reason="not_found",
        )
    if not _record_allowed(record, chat_id, message_id):
        logger.warning(
            "[AI_INTERACTION] request=%s stage=followup_rejected action=%s "
            "failed exc=RequestBindingMismatch chat=%s msg=%s",
            request_id, action, _safe_int(chat_id), _safe_int(message_id),
        )
        return False
    if record.get("closed"):
        return await _show_followup_expired(
            request_id, chat_id, message_id,
            action=action, event=event, reason="closed",
        )
    caps = _record_capabilities(record)
    capability_key = {
        "continue_search": "continue_search",
        "answer_is_wrong": "answer_is_wrong",
    }.get(action)
    if capability_key and not caps.get(capability_key):
        logger.warning(
            "[AI_INTERACTION] request=%s stage=followup_rejected action=%s "
            "failed exc=CapabilityUnsupported chat=%s msg=%s",
            request_id, action, _safe_int(chat_id), _safe_int(message_id),
        )
        return False
    if request_id in _followups_inflight:
        logger.info(
            "[AI_INTERACTION] request=%s stage=followup_duplicate action=%s "
            "ignored=inflight",
            request_id, action,
        )
        return False
    record = await _remember_callback_inline_id(
        request_id, record, event, message_id,
    )
    if engine is None:
        logger.warning(
            "[AI_INTERACTION] request=%s stage=followup_engine action=%s "
            "failed exc=EngineUnavailable",
            request_id, action,
        )
        await _restore_followup_answer(
            record, chat_id, message_id, request_id,
            action=action, event=event,
            note="AI engine is unavailable — the previous answer is unchanged.",
            stage="followup_unavailable_restore",
        )
        return False
    _followups_inflight.add(request_id)
    if background:
        async def _runner() -> None:
            try:
                await _execute_reply_followup(
                    record, request_id, chat_id, message_id,
                    action, engine, event,
                )
            finally:
                _followups_inflight.discard(request_id)

        coro = _runner()
        try:
            from backend.runtime.task_guard import guarded_create_task
            task = guarded_create_task(
                coro, name=f"ai:reply-followup:{action}:{request_id}",
            )
        except Exception as exc:  # noqa: BLE001 — never leave UI on progress
            coro.close()
            _followups_inflight.discard(request_id)
            _log_stage_failure(
                request_id, "followup_schedule", exc, action=action,
            )
            await _restore_followup_answer(
                record, chat_id, message_id, request_id,
                action=action, event=event, stage="followup_schedule_restore",
            )
            return False
        _followup_tasks[request_id] = task

        def _cleanup(done: asyncio.Task, rid: str = request_id) -> None:
            if _followup_tasks.get(rid) is done:
                _followup_tasks.pop(rid, None)

        task.add_done_callback(_cleanup)
        logger.info(
            "[AI_INTERACTION] request=%s stage=followup_scheduled action=%s "
            "chat=%s msg=%s",
            request_id, action, _safe_int(chat_id), _safe_int(message_id),
        )
        return True
    try:
        return await _execute_reply_followup(
            record, request_id, chat_id, message_id,
            action, engine, event,
        )
    finally:
        _followups_inflight.discard(request_id)


async def continue_reply_search(
    request_id: str, chat_id: int, message_id: int,
    *, event: Any = None, engine: Any = None, background: bool = False,
) -> bool:
    """Continue research through the existing AI engine on the same message."""
    return await _reply_followup(
        request_id, chat_id, message_id,
        action="continue_search", event=event, engine=engine,
        background=background,
    )


async def mark_reply_wrong(
    request_id: str, chat_id: int, message_id: int,
    *, event: Any = None, engine: Any = None, background: bool = False,
) -> bool:
    """Run the correction flow through the existing AI engine in place."""
    return await _reply_followup(
        request_id, chat_id, message_id,
        action="answer_is_wrong", event=event, engine=engine,
        background=background,
    )
