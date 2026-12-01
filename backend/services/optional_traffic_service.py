"""Optional outbound-traffic controls — OFF by default, fail closed.

Every control in this module gates an OPTIONAL outbound operation. The
default is OFF and only an explicit owner toggle turns one on; a missing,
malformed or unreadable stored document is resolved to OFF, never to an
enabled default.

What this module deliberately does NOT touch (protected essential traffic):

* the Telegram self client and helper bot sessions, their connection
  maintenance, keepalives, heartbeat, failsafe, RuntimeSupervisor and the
  update dispatcher — none of them is an optional operation;
* the governor's byte accounting, reservation and hard limits, and the
  ``egress_emergency`` admission layer;
* the governor's own Render policy measurement
  (``outbound_bandwidth_service.refresh_policy_snapshot``). Weakening it would
  make admission fail closed and block every governed upload, which would
  break the runtime rather than contain optional traffic. Only the panel's own
  Render metric reads are gated.

Persistence reuses the existing durable ``bot_settings`` JSON-document store
through ``backend.db.client.settings_document_state`` /
``settings_document_write`` — no new table, column or migration. The document
is a single bounded object::

    {"version": 1, "enabled": {"<control key>": true}}

Only known control keys are read, and only a real JSON ``true`` counts as
enabled. The in-memory cache is the gating seam, so a toggle takes effect
immediately without a restart; it is loaded once at startup by
``RuntimeSupervisor.start`` and refreshed on every successful write.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

from backend.db import client as db_client

logger = logging.getLogger(__name__)

DOCUMENT_KEY = "optional_traffic_controls"
DOCUMENT_VERSION = 1

#: How a control is switched. ``runtime`` controls are persisted in this
#: module's own document; ``appearance`` is owned by the Appearance layer and
#: only READ here (its own switch performs the panel-replacement work that a
#: bare setting write would skip).
RUNTIME = "runtime"
APPEARANCE = "appearance"


@dataclass(frozen=True)
class Control:
    key: str
    label: str
    detail: str
    switch: str = RUNTIME
    requires_env: str = ""


CONTROLS: tuple[Control, ...] = (
    Control(
        "render_panel_reads",
        "Render panel metrics",
        "Render bandwidth reads from this panel.",
    ),
    Control(
        "render_sources_diagnostic",
        "Render traffic sources",
        "Render source reads at startup and every 6 h.",
        requires_env="RENDER_BANDWIDTH_SOURCES_DIAGNOSTIC=1",
    ),
    Control(
        "dashboard_reads",
        "Dashboard data reads",
        "Dashboard polling (/api/saves, /api/bio, /api/logs).",
    ),
    Control(
        "provider_catalog_requests",
        "Provider catalog requests",
        "Dashboard model discovery/tests to AI providers.",
    ),
    Control(
        "appearance_images",
        "Appearance preview images",
        "Image renditions for panels and browsers.",
        switch=APPEARANCE,
    ),
)

_BY_KEY: dict[str, Control] = {control.key: control for control in CONTROLS}
_RUNTIME_KEYS: tuple[str, ...] = tuple(
    control.key for control in CONTROLS if control.switch == RUNTIME
)

_lock = asyncio.Lock()
_loaded = False
_readable = False
_enabled: dict[str, bool] = {}


def control_keys() -> tuple[str, ...]:
    return tuple(control.key for control in CONTROLS)


def is_known(key: str) -> bool:
    return (key or "").strip() in _BY_KEY


def _appearance_enabled() -> bool:
    from backend.services import settings_service

    try:
        return settings_service.appearance_preview_enabled() is True
    except Exception:  # noqa: BLE001 — an unreadable setting is OFF
        return False


def is_enabled(key: str) -> bool:
    """The live state of one control. Anything unknown or unloaded is OFF."""
    name = (key or "").strip()
    control = _BY_KEY.get(name)
    if control is None:
        return False
    if control.switch == APPEARANCE:
        return _appearance_enabled()
    return _loaded and _enabled.get(name) is True


def enabled_runtime_keys() -> tuple[str, ...]:
    return tuple(key for key in _RUNTIME_KEYS if is_enabled(key))


def _parse(document: str | None) -> dict[str, bool]:
    """Strictly parse the stored document; anything unexpected means OFF."""
    if not isinstance(document, str) or not document.strip():
        return {}
    try:
        payload = json.loads(document)
    except (TypeError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    raw = payload.get("enabled")
    if not isinstance(raw, dict):
        return {}
    parsed: dict[str, bool] = {}
    for key, value in raw.items():
        if isinstance(key, str) and key in _RUNTIME_KEYS and value is True:
            parsed[key] = True
    return parsed


async def refresh() -> None:
    """Load the durable document once (and after a write). Never raises."""
    global _loaded, _readable, _enabled
    async with _lock:
        document, readable = await db_client.settings_document_state(DOCUMENT_KEY)
        _enabled = _parse(document) if readable else {}
        _readable = bool(readable)
        _loaded = True
        logger.info(
            "[OPTIONAL_TRAFFIC] loaded readable=%s enabled=%s",
            _readable, ",".join(sorted(_enabled)) or "none",
        )


def reset_for_tests() -> None:
    """Testing seam: forget the cache; the next read fails closed."""
    global _loaded, _readable, _enabled
    _loaded = False
    _readable = False
    _enabled = {}


async def set_enabled(key: str, enabled: bool) -> tuple[bool, str]:
    """Toggle one runtime control and persist it.

    Returns ``(persisted, detail)``. A failed durable write leaves the cached
    state untouched (still the previous, fail-closed value) so the panel and
    the runtime can never disagree with the stored truth.
    """
    global _enabled, _loaded
    name = (key or "").strip()
    control = _BY_KEY.get(name)
    if control is None:
        return False, "unknown optional traffic control."
    if control.switch != RUNTIME:
        return False, "this control is switched in its own panel."

    value = bool(enabled)
    async with _lock:
        if not _loaded:
            document, readable = await db_client.settings_document_state(DOCUMENT_KEY)
            current = _parse(document) if readable else {}
        else:
            current = dict(_enabled)
        updated = dict(current)
        if value:
            updated[name] = True
        else:
            updated.pop(name, None)
        payload = json.dumps(
            {"version": DOCUMENT_VERSION, "enabled": updated},
            separators=(",", ":"),
            sort_keys=True,
        )
        written = await db_client.settings_document_write(DOCUMENT_KEY, payload)
        if not written:
            return False, "the durable settings store refused the write."
        _enabled = updated
        _loaded = True
        logger.info("[OPTIONAL_TRAFFIC] %s=%s persisted", name, "on" if value else "off")
        return True, "saved."


def snapshot() -> list[dict[str, Any]]:
    """The panel's read-only view of every control and its live state."""
    rows: list[dict[str, Any]] = []
    for control in CONTROLS:
        rows.append({
            "key": control.key,
            "label": control.label,
            "detail": control.detail,
            "switch": control.switch,
            "requires_env": control.requires_env,
            "enabled": is_enabled(control.key),
        })
    return rows


def summary() -> dict[str, Any]:
    rows = snapshot()
    return {
        "total": len(rows),
        "enabled": sum(1 for row in rows if row["enabled"]),
        "controls": rows,
        "store_readable": _readable,
    }
