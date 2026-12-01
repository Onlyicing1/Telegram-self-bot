"""Optional outbound-traffic controls — default OFF, fail closed, really gated.

These tests exercise the containment layer itself (not just its UI):

  * every optional control starts OFF and a missing/malformed/unreadable stored
    document resolves to OFF,
  * a toggle persists to the existing durable ``bot_settings`` document and is
    restored on the next process start,
  * OFF blocks the actual optional operation (Render panel read, dashboard
    reads, provider catalog requests, the six-hourly source diagnostic),
  * ON allows it again,
  * the governor's own Render policy read is never gated (essential), and no
    Telegram/supervisor/dispatcher path is touched,
  * refreshing or navigating never enables anything, and only the toggled
    control changes.
"""
from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

from backend.helper import panels as panels_mod
from backend.bot.handlers import bandwidth as bw
from backend.bot.handlers import misc
from backend.db import client as db_client
from backend.services import optional_traffic_service as controls
from backend.services import render_bandwidth_sources_diagnostic as sources_mod
from backend.services import settings_service

RUNTIME_KEYS = tuple(
    control.key for control in controls.CONTROLS if control.switch == controls.RUNTIME
)


class _Store:
    """In-memory stand-in for the durable ``bot_settings`` document."""

    def __init__(self, document: str | None = None, *, readable: bool = True, write_ok: bool = True):
        self.document = document
        self.readable = readable
        self.write_ok = write_ok
        self.writes: list[str] = []

    async def read(self, key: str):
        assert key == controls.DOCUMENT_KEY
        return self.document, self.readable

    async def write(self, key: str, value: str) -> bool:
        assert key == controls.DOCUMENT_KEY
        if not self.write_ok:
            return False
        self.document = value
        self.writes.append(value)
        return True


@pytest.fixture(autouse=True)
def _clean_state():
    controls.reset_for_tests()
    settings_service._loaded = False
    settings_service._cache = {}
    yield
    controls.reset_for_tests()
    settings_service._loaded = False
    settings_service._cache = {}


@pytest.fixture(autouse=True)
def _registered_panels():
    misc._register_panels()
    panels_mod.get_lifecycle().sessions.clear_all()
    yield
    panels_mod.get_lifecycle().sessions.clear_all()


def _install(monkeypatch, store: _Store) -> _Store:
    monkeypatch.setattr(db_client, "settings_document_state", store.read)
    monkeypatch.setattr(db_client, "settings_document_write", store.write)
    return store


def _document(**enabled: bool) -> str:
    return json.dumps({"version": 1, "enabled": {k: v for k, v in enabled.items() if v}})


# ── defaults and fail-closed parsing ────────────────────────────────────────


@pytest.mark.asyncio
async def test_every_control_defaults_off_without_a_stored_document(monkeypatch):
    _install(monkeypatch, _Store(None))
    await controls.refresh()

    for row in controls.snapshot():
        assert row["enabled"] is False, row["key"]
    assert controls.summary()["enabled"] == 0
    assert all(controls.is_enabled(key) is False for key in RUNTIME_KEYS)


@pytest.mark.asyncio
async def test_unreadable_store_fails_closed(monkeypatch):
    _install(monkeypatch, _Store(_document(dashboard_reads=True), readable=False))
    await controls.refresh()

    assert all(controls.is_enabled(key) is False for key in RUNTIME_KEYS)
    assert controls.summary()["store_readable"] is False


@pytest.mark.asyncio
async def test_malformed_or_unknown_document_fails_closed(monkeypatch):
    for document in (
        "not json",
        "[]",
        '{"enabled": []}',
        '{"enabled": {"dashboard_reads": "true"}}',
        '{"enabled": {"unknown_control": true, "dashboard_reads": 1}}',
    ):
        controls.reset_for_tests()
        _install(monkeypatch, _Store(document))
        await controls.refresh()
        assert all(controls.is_enabled(key) is False for key in RUNTIME_KEYS), document


@pytest.mark.asyncio
async def test_unloaded_control_is_off_even_if_it_would_be_stored(monkeypatch):
    _install(monkeypatch, _Store(_document(dashboard_reads=True)))
    # No refresh yet: the cache is empty, so the gate must fail closed.
    assert controls.is_enabled("dashboard_reads") is False


def test_unknown_control_key_is_off():
    assert controls.is_enabled("not_a_control") is False
    assert controls.is_known("not_a_control") is False


# ── persistence and runtime changes ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_toggle_persists_and_survives_a_restart(monkeypatch):
    store = _install(monkeypatch, _Store(None))
    await controls.refresh()

    ok, _detail = await controls.set_enabled("dashboard_reads", True)
    assert ok is True
    assert controls.is_enabled("dashboard_reads") is True
    assert len(store.writes) == 1
    assert json.loads(store.writes[0])["enabled"] == {"dashboard_reads": True}

    # Restart: forget the process cache and load the durable document again.
    controls.reset_for_tests()
    await controls.refresh()
    assert controls.is_enabled("dashboard_reads") is True
    assert controls.is_enabled("render_panel_reads") is False


@pytest.mark.asyncio
async def test_failed_write_leaves_the_control_off_and_the_runtime_unchanged(monkeypatch):
    _install(monkeypatch, _Store(None, write_ok=False))
    await controls.refresh()

    ok, detail = await controls.set_enabled("render_panel_reads", True)
    assert ok is False and detail
    assert controls.is_enabled("render_panel_reads") is False


@pytest.mark.asyncio
async def test_toggling_off_removes_only_that_key(monkeypatch):
    store = _install(monkeypatch, _Store(None))
    await controls.refresh()
    await controls.set_enabled("dashboard_reads", True)
    await controls.set_enabled("provider_catalog_requests", True)

    await controls.set_enabled("dashboard_reads", False)
    enabled = json.loads(store.document)["enabled"]
    assert enabled == {"provider_catalog_requests": True}


@pytest.mark.asyncio
async def test_appearance_control_is_read_only_here(monkeypatch):
    _install(monkeypatch, _Store(None))
    await controls.refresh()

    ok, _detail = await controls.set_enabled("appearance_images", True)
    assert ok is False
    assert controls.is_enabled("appearance_images") is False


# ── real gates ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_panel_render_read_is_blocked_when_off(monkeypatch):
    from backend.services import render_bandwidth_service

    called = False

    async def _boom(**_kwargs):
        nonlocal called
        called = True
        raise AssertionError("Render must not be queried while the control is OFF")

    monkeypatch.setattr(render_bandwidth_service, "get_render_bandwidth_usage", _boom)

    result = await bw._render_usage()

    assert called is False
    assert result["available"] is False
    assert result["disabled"] is True


@pytest.mark.asyncio
async def test_panel_render_read_runs_when_enabled(monkeypatch):
    from backend.services import render_bandwidth_service

    _install(monkeypatch, _Store(None))
    await controls.refresh()
    await controls.set_enabled("render_panel_reads", True)
    monkeypatch.setattr(
        render_bandwidth_service,
        "get_render_bandwidth_usage",
        AsyncMock(return_value={"available": True}),
    )

    assert (await bw._render_usage())["available"] is True


@pytest.mark.asyncio
async def test_governor_policy_render_reader_is_never_gated(monkeypatch):
    """The governor's own Render measurement is essential safety, not optional."""
    from backend.services import outbound_bandwidth_service as governor
    from backend.services import render_bandwidth_service

    reader = AsyncMock(return_value={"available": True})
    monkeypatch.setattr(render_bandwidth_service, "get_render_bandwidth_usage", reader)

    # The optional panel control is OFF (default).
    assert controls.is_enabled("render_panel_reads") is False
    result = await governor._default_render_usage_reader()

    assert result == {"available": True}
    reader.assert_awaited_once()


@pytest.mark.asyncio
async def test_source_diagnostic_does_not_run_when_the_control_is_off(monkeypatch):
    monkeypatch.setenv(sources_mod.ENABLE_ENV, "1")
    monkeypatch.setenv("RENDER_API_KEY", "key")
    monkeypatch.setenv("RENDER_SERVICE_ID", "srv")
    _install(monkeypatch, _Store(None))
    await controls.refresh()
    monkeypatch.setattr(sources_mod, "_last_run", 0.0)

    fetch = AsyncMock()
    monkeypatch.setattr(sources_mod, "_fetch", fetch)

    result = await sources_mod.maybe_run_if_enabled()

    assert result["ran"] is False
    assert result["reason"] == "optional_traffic_off"
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_dashboard_reads_do_not_touch_the_database_when_off(monkeypatch):
    from fastapi.testclient import TestClient

    from backend.web import app as web_app

    _install(monkeypatch, _Store(None))
    await controls.refresh()

    async def _boom(*_args, **_kwargs):
        raise AssertionError("dashboard reads must not reach the database while OFF")

    monkeypatch.setattr(db_client, "list_saves", _boom)
    monkeypatch.setattr(db_client, "get_bio_state", _boom)
    monkeypatch.setattr(db_client, "list_logs", _boom)

    client = TestClient(web_app.app)
    saves = client.get("/api/saves").json()
    bio = client.get("/api/bio").json()
    logs = client.get("/api/logs").json()

    assert saves["disabled"] is True and saves["items"] == [] and saves["total"] == 0
    assert bio["disabled"] is True
    assert logs["disabled"] is True and logs["logs"] == []


@pytest.mark.asyncio
async def test_dashboard_reads_run_when_enabled(monkeypatch):
    from fastapi.testclient import TestClient

    from backend.web import app as web_app

    _install(monkeypatch, _Store(None))
    await controls.refresh()
    await controls.set_enabled("dashboard_reads", True)
    monkeypatch.setattr(db_client, "list_saves", AsyncMock(return_value=([{"code": "S0001"}], 1)))
    monkeypatch.setattr(db_client, "get_bio_state", AsyncMock(return_value={"last_bio": "x"}))
    monkeypatch.setattr(db_client, "list_logs", AsyncMock(return_value=[{"line": "x"}]))

    client = TestClient(web_app.app)
    assert client.get("/api/saves").json() == {"items": [{"code": "S0001"}], "total": 1}
    assert client.get("/api/bio").json() == {"last_bio": "x"}
    assert client.get("/api/logs").json() == {"logs": [{"line": "x"}]}


@pytest.mark.asyncio
async def test_provider_catalog_requests_are_refused_when_off(monkeypatch):
    from fastapi.testclient import TestClient

    from backend.ai import discovery
    from backend.web import app as web_app

    _install(monkeypatch, _Store(None))
    await controls.refresh()

    called = False

    async def _boom():
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(discovery, "discover_providers", _boom)

    client = TestClient(web_app.app)
    response = client.get("/api/ai/models")

    assert response.status_code == 503
    assert response.json()["detail"]["disabled"] is True
    assert called is False


# ── panel UI: real state, explicit switch, no accidental enablement ─────────


@pytest.mark.asyncio
async def test_controls_view_reports_every_control_as_off(monkeypatch):
    _install(monkeypatch, _Store(None))
    await controls.refresh()

    title, text, buttons = await bw._controls_view()

    assert title == "Traffic Controls"
    assert "Enabled 0 of 5" in text
    for control in controls.CONTROLS:
        assert control.label in text
    # Only runtime controls get a switch; the Appearance one is read-only here.
    toggle_data = [
        data
        for row in buttons
        for _label, data in _flatten([row])
        if data.startswith(f"action:{bw.TOGGLE_ACTION}:")
    ]
    assert sorted(toggle_data) == sorted(
        f"action:{bw.TOGGLE_ACTION}:{key}" for key in RUNTIME_KEYS
    )
    assert f"action:{bw.REFRESH_ACTION}:controls" in _flatten(buttons)[-1][1]


def _flatten(rows) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for row in rows:
        cells = row if isinstance(row, list) else [row]
        for btn in cells:
            data = getattr(btn, "data", None) or b""
            if isinstance(data, bytes):
                data = data.decode("utf-8", errors="replace")
            out.append((getattr(btn, "text", ""), str(data)))
    return out


@pytest.mark.asyncio
async def test_toggle_action_flips_one_control_and_persists(monkeypatch):
    store = _install(monkeypatch, _Store(None))
    await controls.refresh()

    title, text, _buttons = await bw._toggle_action(None, "dashboard_reads", 1)

    assert title == "Traffic Controls"
    assert "is now ON" in text
    assert controls.is_enabled("dashboard_reads") is True
    assert controls.is_enabled("render_panel_reads") is False
    assert json.loads(store.document)["enabled"] == {"dashboard_reads": True}

    _title, text, _buttons = await bw._toggle_action(None, "dashboard_reads", 1)
    assert "is now OFF" in text
    assert controls.is_enabled("dashboard_reads") is False


@pytest.mark.asyncio
async def test_toggle_action_refuses_appearance_and_unknown_keys(monkeypatch):
    _install(monkeypatch, _Store(None))
    await controls.refresh()

    for key in ("appearance_images", "not_a_control"):
        _title, text, _buttons = await bw._toggle_action(None, key, 1)
        assert "nothing changed" in text
    assert controls.summary()["enabled"] == 0


@pytest.mark.asyncio
async def test_refresh_and_navigation_never_enable_a_control(monkeypatch):
    store = _install(monkeypatch, _Store(None))
    await controls.refresh()

    for _ in range(3):
        await bw._refresh_action(None, "controls", 1)
        await bw._controls_view()
        await bw._overview()

    assert controls.summary()["enabled"] == 0
    assert store.writes == []


@pytest.mark.asyncio
async def test_category_view_shows_the_switch_state(monkeypatch):
    _install(monkeypatch, _Store(None))
    await controls.refresh()
    await controls.set_enabled("provider_catalog_requests", True)

    _title, _text, buttons = await bw._http_view()
    flattened = _flatten(buttons)
    assert any(
        data == f"action:{bw.TOGGLE_ACTION}:provider_catalog_requests"
        and "Turn OFF" in label
        for label, data in flattened
    )


def test_toggle_action_is_registered():
    from backend.helper.panels import get_action

    assert get_action(bw.TOGGLE_ACTION) is bw._toggle_action
    assert bw.PANEL_ID in {"bandwidth"}
