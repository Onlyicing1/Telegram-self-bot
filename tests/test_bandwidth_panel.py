"""Bandwidth panel — category UI, caption safety, and accounting separation.

The panel is a Settings child rendered on the Glass UI panel message. These
tests cover:

  * the Settings entry point and the registered category panel,
  * a compact overview that is always inside Telegram's caption ceiling,
  * every category COLLAPSED until its own button is clicked,
  * one category opened at a time, with Back returning to the category menu,
  * Refresh re-reading only the selected view,
  * owner authorization and stale/unknown category handling,
  * missing metrics shown as unavailable, never as a real zero,
  * transport and media payload reported separately (never summed),
  * the caption-too-long edit retry.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

# Import the helper package before the handlers (misc pulls diagnostics, whose
# first import of the helper package would otherwise re-enter it).
from backend.helper import panels as panels_mod
from backend.helper import symbols as sym

from backend.bot.handlers import bandwidth as bw
from backend.bot.handlers import misc
from backend.helper.panel_registry import get_panel_parent, has_panel
from backend.helper.panels import get_action, get_panel
from backend.observability import egress_attribution as attribution_mod
from backend.services import egress_emergency
from backend.services import outbound_bandwidth_service as governor
from backend.services import render_bandwidth_service as render_bw
from backend.services import render_bandwidth_sources_diagnostic as sources_mod

@pytest.fixture(autouse=True)
def _registered_panels():
    misc._register_panels()
    panels_mod.get_lifecycle().sessions.clear_all()
    yield
    panels_mod.get_lifecycle().sessions.clear_all()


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


def _usage(**overrides) -> dict:
    base = {
        "available": True,
        "detail": "",
        "daily_period": "2026-12-01",
        "monthly_period": "2026-12",
        "daily_used_bytes": 12_000_000,
        "daily_limit_bytes": 150_000_000,
        "daily_remaining_bytes": 138_000_000,
        "monthly_used_bytes": 50_000_000,
        "monthly_limit_bytes": 4_000_000_000,
        "monthly_remaining_bytes": 3_950_000_000,
        "state": "normal",
        "policy_floor_bytes": 0,
        "policy_tier": 0,
    }
    base.update(overrides)
    return base


def _render_usage(**overrides) -> dict:
    base = {
        "available": True,
        "daily_period": "2026-12-01",
        "monthly_period": "2026-12",
        "daily_used_bytes": 512_400_000,
        "monthly_used_bytes": 512_400_000,
        "latest_data_at": "2026-12-01T20:00:00Z",
        "data_points": 12,
        "missing_hours": 0,
        "monthly_is_partial": True,
        "monthly_coverage_start": "2026-11-02T00:00:00Z",
        "monthly_days_covered": 30,
        "monthly_month_days": 31,
    }
    base.update(overrides)
    return base


def _bucket(**overrides) -> dict:
    base = {
        "exact_payload_bytes": 0,
        "estimated_payload_bytes": 0,
        "exact_inbound_bytes": 0,
        "operation_count": 0,
        "inbound_operation_count": 0,
        "failed_operation_count": 0,
        "unmeasured_operations": 0,
        "unmeasured_inbound_operations": 0,
        "incomplete_inbound_streams": 0,
    }
    base.update(overrides)
    return base


def _attribution(**overrides) -> dict:
    transport_self = {
        "outbound_bytes": 1_000_000,
        "inbound_bytes": 5_000_000,
        "send_operations": 100,
        "recv_operations": 200,
        "connections": 2,
    }
    transport_helper = {
        "outbound_bytes": 40_000,
        "inbound_bytes": 60_000,
        "send_operations": 10,
        "recv_operations": 20,
        "connections": 1,
    }
    base = {
        "enabled": True,
        "status": "recording",
        "window_started_utc": "2026-12-01T00:00:00Z",
        "captured_at_utc": "2026-12-01T20:00:00Z",
        "month": "2026-12",
        "categories": {},
        "month_categories": {
            "telegram_self_upload": {"deep_save": _bucket(exact_payload_bytes=900_000, operation_count=2)},
            "telegram_helper": {"helper": _bucket(exact_payload_bytes=40_000, operation_count=1)},
            "openai": {"openai": _bucket(exact_payload_bytes=100_000, exact_inbound_bytes=300_000, operation_count=4)},
        },
        "totals": _bucket(),
        "month_totals": _bucket(operation_count=7, exact_payload_bytes=1_040_000),
        "transport": {"telegram_self_transport": dict(transport_self)},
        "transport_month": {
            "telegram_self_transport": dict(transport_self),
            "telegram_helper_transport": dict(transport_helper),
        },
        "transport_totals": dict(transport_self),
        "transport_month_totals": {
            "outbound_bytes": 1_040_000,
            "inbound_bytes": 5_060_000,
            "send_operations": 110,
            "recv_operations": 220,
            "connections": 3,
        },
        "measurement_failures": 0,
    }
    base.update(overrides)
    return base


def _emergency(**overrides) -> dict:
    base = {
        "valid": True,
        "enabled": True,
        "limits": {
            "max_transfer_bytes": 10 * 1024 * 1024,
            "daily_cap_bytes": 64 * 1024 * 1024,
            "max_concurrent": 1,
            "large_transfer_min_bytes": 8 * 1024 * 1024,
        },
        "process": {
            "active": 0,
            "inflight_bytes": 0,
            "peak_active": 1,
            "admitted": 3,
            "refused": 1,
            "last_refusal": "emergency_daily_transfer_budget",
        },
        "usage": {
            "available": True,
            "daily_used_bytes": 20_000_000,
            "daily_remaining_bytes": 44_000_000,
        },
        "transfers_allowed": True,
        "large_transfers_allowed": False,
        "refusal_reason": "",
    }
    base.update(overrides)
    return base


def _stub(monkeypatch, *, usage=None, render=None, policy=None, snapshot=None, sources=None, emergency=None):
    # These tests cover rendering, not containment: treat the optional Render
    # panel read as enabled so the view receives its stubbed metric.
    monkeypatch.setattr(bw, "_control_enabled", lambda key: True)
    monkeypatch.setattr(governor, "get_outbound_usage", AsyncMock(return_value=usage or _usage()))
    monkeypatch.setattr(
        render_bw, "get_render_bandwidth_usage", AsyncMock(return_value=render or _render_usage())
    )
    monkeypatch.setattr(governor, "get_policy_snapshot", lambda now=None: policy or {
        "trusted": True,
        "tier": 0,
        "effective_monthly_bytes": 512_400_000,
        "policy_floor_bytes": 0,
        "render_monthly_bytes": 512_400_000,
        "governor_monthly_bytes": 50_000_000,
        "measurement_status": "trusted",
        "measurement_detail": "",
        "checked_at": "2026-12-01T11:55:00Z",
    })
    monkeypatch.setattr(attribution_mod, "snapshot", lambda: snapshot or _attribution())
    monkeypatch.setattr(sources_mod, "last_snapshot", lambda: sources)
    monkeypatch.setattr(
        egress_emergency, "get_status", AsyncMock(return_value=emergency or _emergency())
    )


# ── 1. Entry point and registration ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_settings_panel_contains_the_bandwidth_button():
    _, _, rows = await misc._settings_panel_handler(None, "")
    data = dict(_flatten(rows))
    assert data["Bandwidth Usage"] == "panel:bandwidth"
    for label, expected in (
        ("Toggle Auto-close", "action:settings_toggle_autoclose"),
        ("Font", "panel:font"),
    ):
        assert data[label] == expected


def test_bandwidth_panels_and_refresh_action_are_registered():
    assert has_panel("bandwidth")
    assert has_panel("bandwidth_view")
    assert get_panel("bandwidth") is bw._overview_handler
    assert get_panel("bandwidth_view") is bw._view_handler
    assert get_panel_parent("bandwidth") == "settings"
    assert get_panel_parent("bandwidth_view") == "bandwidth"
    assert get_action("bandwidth_refresh") is bw._refresh_action


# ── 2. Compact overview and caption safety ──────────────────────────────────


@pytest.mark.asyncio
async def test_overview_shows_the_three_sources_separately(monkeypatch):
    _stub(monkeypatch)
    title, body, _ = await bw._overview_handler(None, "")

    assert title == "Bandwidth"
    assert "**Render platform**" in body
    assert "512.400 MB" in body
    assert "**Governor (tracked uploads)**" in body
    assert "50.000 MB" in body
    assert "Monthly difference (Render − governor)" in body
    assert "462.400 MB" in body
    assert "different measurements" in body.lower() or "Different measurements" in body


@pytest.mark.asyncio
async def test_overview_is_compact_and_never_exceeds_the_caption_limit(monkeypatch):
    _stub(
        monkeypatch,
        usage={"available": False, "detail": "x" * 2000},
        render={"available": False, "detail": "y" * 2000},
    )
    title, body, _ = await bw._overview_handler(None, "")
    from backend.helper.panel_render import render_edit

    text, _ = render_edit(title, body, [])
    assert len(text) <= panels_mod.CAPTION_LIMIT_CHARS
    assert bw._TRIM_MARKER in body


@pytest.mark.asyncio
async def test_missing_metrics_are_unavailable_not_zero(monkeypatch):
    _stub(
        monkeypatch,
        usage={"available": False, "detail": "accounting state is unavailable"},
        render={"available": False, "detail": "Render API returned HTTP 403."},
    )
    _, body, _ = await bw._overview_handler(None, "")
    assert "Unavailable — accounting state is unavailable" in body
    assert "Unavailable — Render API returned HTTP 403." in body
    assert "not calculable" in body
    assert "0 B" not in body


@pytest.mark.asyncio
async def test_every_category_view_fits_the_caption_limit(monkeypatch):
    from backend.helper.panel_render import render_edit

    long_text = "z" * 500
    _stub(
        monkeypatch,
        usage={"available": False, "detail": long_text},
        render={"available": False, "detail": long_text},
        policy={"trusted": False, "detail": long_text, "measurement_detail": long_text},
        emergency={"valid": False, "error": long_text},
        snapshot=_attribution(
            status="measurement_incomplete",
            month_totals=_bucket(unmeasured_operations=99, failed_operation_count=99),
        ),
        sources={"ran": True, "ok": False, "reason": long_text},
    )
    for key, _label in bw.CATEGORIES:
        title, body, _ = await bw._build_view(key)
        text, _ = render_edit(title, body, [])
        assert len(text) <= panels_mod.CAPTION_LIMIT_CHARS, key


# ── 3. Collapsed by default, one category at a time ─────────────────────────


@pytest.mark.asyncio
async def test_all_categories_are_collapsed_in_the_overview(monkeypatch):
    _stub(monkeypatch)
    _, body, rows = await bw._overview_handler(None, "")

    buttons = dict(_flatten(rows))
    for key, label in bw.CATEGORIES:
        assert buttons[label] == f"panel:bandwidth_view:{key}"
    assert buttons[sym.label(sym.OP_REFRESH, "Refresh")] == "action:bandwidth_refresh:overview"

    # No category's detail leaks into the default view.
    for marker in ("Transport out", "**HTTP bodies**", "**Mode:**", "Largest outbound labels"):
        assert marker not in body


@pytest.mark.asyncio
async def test_clicking_one_category_opens_only_that_category(monkeypatch):
    _stub(monkeypatch)

    render_title, render_body, render_rows = await bw._view_handler(None, "render")
    assert render_title == "Render Usage"
    assert "**Month (UTC)**" in render_body
    assert "Render platform" not in render_body
    assert "Governor (tracked uploads)" not in render_body
    assert "Transport out" not in render_body
    assert dict(_flatten(render_rows))[sym.label(sym.OP_REFRESH, "Refresh")] == (
        "action:bandwidth_refresh:render"
    )

    self_title, self_body, _ = await bw._view_handler(None, "self")
    assert self_title == "Telegram Self Traffic"
    assert "Transport out 1.000 MB" in self_body
    assert "Render platform" not in self_body
    assert "Governor (tracked uploads)" not in self_body


@pytest.mark.asyncio
async def test_stale_or_unknown_category_falls_back_to_the_menu(monkeypatch):
    _stub(monkeypatch)
    title, body, rows = await bw._view_handler(None, "removed_category")
    assert title == "Bandwidth"
    assert "no longer available" in body
    assert "panel:bandwidth_view:render" in dict(_flatten(rows)).values()


@pytest.mark.asyncio
async def test_back_navigation_returns_to_the_category_menu(monkeypatch):
    _stub(monkeypatch)
    sessions = panels_mod.get_lifecycle().sessions
    sessions.create(1, 2, "menu", "")
    sessions.push_nav(1, 2, "settings", "")
    sessions.push_nav(1, 2, "bandwidth", "")
    sessions.push_nav(1, 2, "bandwidth_view", "render")

    paint = await panels_mod._handle_navigation(None, "back", 1, 2, 7)
    assert paint is not None
    panel_id, result, home_view = paint
    title, body, rows = panels_mod._extract_render_result(result)
    assert panel_id == "bandwidth"
    assert home_view is True
    assert title == "Bandwidth"
    assert "panel:bandwidth_view:render" in dict(_flatten(rows)).values()


@pytest.mark.asyncio
async def test_refresh_refreshes_only_the_selected_view(monkeypatch):
    _stub(monkeypatch)
    sessions = panels_mod.get_lifecycle().sessions
    sessions.create(1, 2, "bandwidth", "")
    sessions.push_nav(1, 2, "bandwidth_view", "render")

    title, body, rows = await bw._refresh_action(None, "render", 1)
    assert title == "Render Usage"
    assert "Refreshed" in body
    assert "Transport out" not in body
    assert "Governor (tracked uploads)" not in body
    # The selected view is still the current one — nothing was expanded.
    assert sessions.current_nav(1, 2) == ("bandwidth_view", "render")


# ── 4. Authorization and callback safety ────────────────────────────────────


class _FakeClient:
    def on(self, *args, **kwargs):
        def decorator(fn):
            self.handler = fn
            return fn

        return decorator


class _FakeCallback:
    def __init__(self, *, sender_id: int, chat_id: int = 1, msg_id: int = 2, query_id: int = 1):
        self.sender_id = sender_id
        self.chat_id = chat_id
        self.message_id = msg_id
        self.data = b"panel:bandwidth_view:render"
        self.query = type("Q", (), {"query_id": query_id})()
        self.answer = AsyncMock()
        self.edit = AsyncMock()


@pytest.mark.asyncio
async def test_non_owner_callback_is_rejected_and_owner_is_dispatched(monkeypatch):
    from backend.services import settings_service

    monkeypatch.setattr(settings_service, "is_owner_only", lambda: True)
    called: list[str] = []

    async def _spy(event, extra):
        called.append(extra)
        return "Bandwidth category", "spy view", []

    from backend.helper.panels import InlinePanelBuilder
    from backend.helper import register_panel

    register_panel("bandwidth_view", _spy, parent="bandwidth")
    panels_mod.get_lifecycle().sessions.create(1, 2, "bandwidth_view", "render")

    client = _FakeClient()
    panels_mod.register_callback_handlers(client, owner_id=7)

    non_owner = _FakeCallback(sender_id=99, query_id=1001)
    await client.handler(non_owner)
    assert called == []
    non_owner.edit.assert_not_awaited()

    owner = _FakeCallback(sender_id=7, query_id=1002)
    await client.handler(owner)
    assert called == ["render"]
    owner.edit.assert_awaited()


@pytest.mark.asyncio
async def test_caption_too_long_edit_is_retried_with_a_bounded_view(monkeypatch):
    class MediaCaptionTooLongError(Exception):
        pass

    event = AsyncMock()
    event.edit = AsyncMock(side_effect=[MediaCaptionTooLongError(), None])

    text = "**Bandwidth**\n\n" + "\n".join(f"line {i}" for i in range(400))
    painted = await panels_mod._safe_edit(event, text, [], 5, 6)

    assert painted is True
    assert event.edit.await_count == 2
    retried = event.edit.await_args_list[1].args[0]
    assert len(retried) <= panels_mod.CAPTION_LIMIT_CHARS
    assert panels_mod._CAPTION_TRIM_MARKER in retried
    assert retried.startswith("**Bandwidth**")


def test_caption_detection_is_narrow():
    class OtherError(Exception):
        pass

    assert panels_mod._is_caption_too_long(Exception("The caption is too long")) is True
    assert panels_mod._is_caption_too_long(OtherError("message too long")) is False


# ── 5. Accounting separation and data views ────────────────────────────────


@pytest.mark.asyncio
async def test_media_payload_is_a_subset_and_is_never_added_to_transport(monkeypatch):
    _stub(monkeypatch)
    _, body, _ = await bw._view_handler(None, "self")

    assert "Transport out 1.000 MB" in body
    assert "Media payload out 900.0 KB" in body
    # 1,000,000 + 900,000 must never be presented as a combined total.
    assert "1.900 MB" not in body
    assert "subset" in body


@pytest.mark.asyncio
async def test_http_view_aggregates_only_non_telegram_categories(monkeypatch):
    _stub(monkeypatch)
    _, body, _ = await bw._view_handler(None, "http")
    assert "Outbound 100.0 KB over 4 requests" in body
    assert "Inbound 300.0 KB" in body
    assert "openai 100.0 KB" in body
    # Telegram media is not an HTTP body category.
    assert "900.0 KB" not in body


@pytest.mark.asyncio
async def test_governor_view_shows_the_cached_policy_observation(monkeypatch):
    _stub(
        monkeypatch,
        policy={
            "trusted": True,
            "tier": 50,
            "effective_monthly_bytes": 2_100_000_000,
            "policy_floor_bytes": 2_000_000_000,
            "measurement_status": "trusted",
            "measurement_detail": "",
            "checked_at": "2026-12-01T11:55:00Z",
        },
    )
    _, body, _ = await bw._view_handler(None, "governor")
    assert "Tier 50%" in body
    assert "2.100 GB" in body
    assert "2.000 GB" in body
    assert "not a network meter" in body


@pytest.mark.asyncio
async def test_emergency_view_reports_the_real_containment_status(monkeypatch):
    _stub(monkeypatch)
    title, body, _ = await bw._view_handler(None, "emergency")
    assert title == "Emergency Egress"
    assert "**Mode:** ON" in body
    assert "**Single-transfer limit:** 10.0 MiB" in body
    assert "0 active of 1" in body
    assert "used 20.000 MB of 67.109 MB" in body
    assert "remaining 44.000 MB" in body
    assert "large transfers refused" in body
    assert "3 admitted · 1 refused" in body
    assert "no threshold" in body.lower() or "changes no threshold" in body


@pytest.mark.asyncio
async def test_emergency_view_reports_a_misconfiguration_honestly(monkeypatch):
    _stub(
        monkeypatch,
        emergency={
            "valid": False,
            "error": "invalid EGRESS_EMERGENCY_MAX_TRANSFER_MB",
        },
    )
    _, body, _ = await bw._view_handler(None, "emergency")
    assert "Misconfigured" in body
    assert "invalid EGRESS_EMERGENCY_MAX_TRANSFER_MB" in body


@pytest.mark.asyncio
async def test_render_view_uses_the_traffic_source_snapshot_when_available(monkeypatch):
    _stub(
        monkeypatch,
        sources={
            "ran": True,
            "ok": True,
            "window_start": "2026-12-01T00:00:00Z",
            "window_end": "2026-12-01T20:00:00Z",
            "hours_with_any_data": 20,
            "missing_hours": 0,
            "parts_match_total": True,
            "sources": {
                "http": {"bytes_total": 100_000_000, "points": 20, "missing_hours": 0},
                "nat": {"bytes_total": 400_000_000, "points": 20, "missing_hours": 0},
            },
        },
    )
    _, body, _ = await bw._view_handler(None, "render")
    assert "http 100.000 MB" in body
    assert "nat 400.000 MB" in body


@pytest.mark.asyncio
async def test_render_view_reports_the_diagnostic_as_off(monkeypatch):
    _stub(monkeypatch, sources=None)
    _, body, _ = await bw._view_handler(None, "render")
    assert "Not collected" in body


@pytest.mark.asyncio
async def test_diagnostics_explains_the_measurement_gap(monkeypatch):
    _stub(
        monkeypatch,
        sources={"ran": True, "ok": True, "sources": {}, "hours_with_any_data": 1},
    )
    _, body, _ = await bw._view_handler(None, "diagnostics")
    assert "Residual (Render − attributed)" in body
    assert "trafficSource" in body
    assert "admission ledger" in body
    assert "FastAPI responses" in body
