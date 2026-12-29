"""Automatic model fallback settings — persisted runtime policy.

The owner configures the shared tested-model fallback from
Settings -> AI -> Model Fallback. Values live in ONE bounded durable
``bot_settings`` JSON document through the existing
``settings_document_state`` / ``settings_document_write`` store, so no new
table, column or migration is needed. The in-memory cache is the runtime seam:
a successful write updates the live ``ProviderManager`` immediately, and the
supervisor loads the document once at startup so a restart keeps the policy.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

from backend.db import client as db_client

logger = logging.getLogger(__name__)

DOCUMENT_KEY = "ai_automatic_fallback:v1"
SCHEMA_VERSION = 1

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "failure_threshold": 5,
    "quarantine_seconds": 600,
}
MIN_FAILURE_THRESHOLD = 1
MAX_FAILURE_THRESHOLD = 20
MIN_QUARANTINE_SECONDS = 1
MAX_QUARANTINE_SECONDS = 86400

_lock = asyncio.Lock()
_loaded = False
_cache: dict[str, Any] = dict(DEFAULTS)


def _valid_bool(value: Any) -> bool:
    return isinstance(value, bool)


def _valid_int(value: Any, low: int, high: int) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and low <= value <= high
    )


def normalize(value: Any) -> dict[str, Any]:
    """Coerce one stored/partial value to valid settings; invalid -> default."""
    source = value if isinstance(value, dict) else {}
    enabled = source.get("enabled")
    threshold = source.get("failure_threshold")
    quarantine = source.get("quarantine_seconds")
    return {
        "enabled": enabled if _valid_bool(enabled) else DEFAULTS["enabled"],
        "failure_threshold": (
            threshold
            if _valid_int(threshold, MIN_FAILURE_THRESHOLD, MAX_FAILURE_THRESHOLD)
            else DEFAULTS["failure_threshold"]
        ),
        "quarantine_seconds": (
            quarantine
            if _valid_int(quarantine, MIN_QUARANTINE_SECONDS, MAX_QUARANTINE_SECONDS)
            else DEFAULTS["quarantine_seconds"]
        ),
    }


def current() -> dict[str, Any]:
    """The live settings snapshot (copied)."""
    return dict(_cache)


def is_loaded() -> bool:
    return _loaded


def reset_for_tests() -> None:
    global _loaded, _cache
    _loaded = False
    _cache = dict(DEFAULTS)


def _parse(raw: str | None) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw.strip():
        return dict(DEFAULTS)
    try:
        document = json.loads(raw)
    except (TypeError, ValueError):
        return dict(DEFAULTS)
    if not isinstance(document, dict):
        return dict(DEFAULTS)
    if document.get("schema_version") != SCHEMA_VERSION:
        return dict(DEFAULTS)
    return normalize(document)


def validate_update(
    *,
    enabled: Any = None,
    failure_threshold: Any = None,
    quarantine_seconds: Any = None,
) -> tuple[bool, str]:
    if enabled is not None and not _valid_bool(enabled):
        return False, "Automatic fallback must be on or off."
    if failure_threshold is not None and not _valid_int(
        failure_threshold, MIN_FAILURE_THRESHOLD, MAX_FAILURE_THRESHOLD
    ):
        return (
            False,
            f"Failure threshold must be a whole number from "
            f"{MIN_FAILURE_THRESHOLD} to {MAX_FAILURE_THRESHOLD}.",
        )
    if quarantine_seconds is not None and not _valid_int(
        quarantine_seconds, MIN_QUARANTINE_SECONDS, MAX_QUARANTINE_SECONDS
    ):
        return (
            False,
            f"Quarantine duration must be a whole number of seconds from "
            f"{MIN_QUARANTINE_SECONDS} to {MAX_QUARANTINE_SECONDS}.",
        )
    return True, ""


def apply_to_runtime(settings: dict[str, Any] | None = None) -> None:
    """Push the current policy into the live ProviderManager (never raises)."""
    try:
        from backend.ai.engine.engine import get_engine

        manager = get_engine().provider_manager
        manager.apply_fallback_settings(dict(settings or _cache))
    except Exception as exc:  # noqa: BLE001 — settings still persist without an engine
        logger.debug("[AI_FALLBACK_SETTINGS] runtime apply skipped: %s", exc)


async def load() -> dict[str, Any]:
    """Load the durable settings once and apply them to the runtime."""
    global _loaded, _cache
    async with _lock:
        try:
            raw, readable = await db_client.settings_document_state(DOCUMENT_KEY)
        except Exception as exc:  # noqa: BLE001 — a read failure keeps defaults
            logger.warning("[AI_FALLBACK_SETTINGS] read failed: %s", type(exc).__name__)
            raw, readable = None, False
        _cache = _parse(raw) if readable else dict(DEFAULTS)
        _loaded = True
        logger.info(
            "AI_FALLBACK_SETTINGS loaded readable=%s enabled=%s threshold=%s quarantine_s=%s",
            bool(readable), _cache["enabled"], _cache["failure_threshold"],
            _cache["quarantine_seconds"],
        )
        snapshot = dict(_cache)
    apply_to_runtime(snapshot)
    return snapshot


async def ensure_loaded() -> dict[str, Any]:
    if not _loaded:
        return await load()
    return current()


async def update(
    *,
    enabled: Any = None,
    failure_threshold: Any = None,
    quarantine_seconds: Any = None,
) -> tuple[bool, str]:
    """Validate, persist and apply one settings change."""
    global _loaded, _cache
    ok, error = validate_update(
        enabled=enabled,
        failure_threshold=failure_threshold,
        quarantine_seconds=quarantine_seconds,
    )
    if not ok:
        return False, error
    async with _lock:
        updated = current()
        if enabled is not None:
            updated["enabled"] = enabled
        if failure_threshold is not None:
            updated["failure_threshold"] = failure_threshold
        if quarantine_seconds is not None:
            updated["quarantine_seconds"] = quarantine_seconds
        if updated == current():
            _cache = updated
            _loaded = True
            snapshot = dict(_cache)
            apply_to_runtime(snapshot)
            return True, "Saved."
        document = {
            "schema_version": SCHEMA_VERSION,
            "enabled": updated["enabled"],
            "failure_threshold": updated["failure_threshold"],
            "quarantine_seconds": updated["quarantine_seconds"],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        payload = json.dumps(document, separators=(",", ":"), sort_keys=True)
        try:
            written = await db_client.settings_document_write(DOCUMENT_KEY, payload)
        except Exception as exc:  # noqa: BLE001 — report an unpersisted change
            logger.warning("[AI_FALLBACK_SETTINGS] write failed: %s", type(exc).__name__)
            written = False
        if not written:
            return False, "The settings store refused the write; nothing changed."
        _cache = updated
        _loaded = True
        snapshot = dict(_cache)
    apply_to_runtime(snapshot)
    logger.info(
        "AI_FALLBACK_SETTINGS updated enabled=%s threshold=%s quarantine_s=%s",
        snapshot["enabled"], snapshot["failure_threshold"],
        snapshot["quarantine_seconds"],
    )
    return True, "Saved."
