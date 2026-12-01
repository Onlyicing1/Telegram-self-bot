"""Render Usage category — the platform metric stays its own view.

Render's ``/v1/metrics/bandwidth`` value is reported verbatim: today, month,
latest point, coverage and completeness. It is never combined with the
governor's tracked payload, and an unavailable metric is shown as unavailable.
"""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from backend.helper import panels as panels_mod
from backend.bot.handlers import bandwidth as bw
from backend.bot.handlers import misc
from backend.observability import egress_attribution as attribution_mod
from backend.services import outbound_bandwidth_service as governor
from backend.services import render_bandwidth_service as render_bw
from backend.services import render_bandwidth_sources_diagnostic as sources_mod


@pytest.fixture(autouse=True)
def _optional_render_read_enabled(monkeypatch):
    # Rendering coverage: the optional Render panel read is ON for these tests.
    monkeypatch.setattr(bw, "_control_enabled", lambda key: True)


@pytest.fixture(autouse=True)
def _registered_panels():
    misc._register_panels()
    panels_mod.get_lifecycle().sessions.clear_all()
    yield
    panels_mod.get_lifecycle().sessions.clear_all()


def _render(**overrides) -> dict:
    base = {
        "available": True,
        "daily_period": "2026-12-01",
        "monthly_period": "2026-12",
        "daily_used_bytes": 512_400_000,
        "monthly_used_bytes": 3_950_000_000,
        "latest_data_at": "2026-12-01T15:00:00Z",
        "data_points": 337,
        "missing_hours": 2,
        "monthly_is_partial": True,
        "monthly_coverage_start": "2026-11-02T00:00:00Z",
    }
    base.update(overrides)
    return base


@pytest.mark.asyncio
async def test_render_category_reports_the_platform_metric_only(monkeypatch):
    monkeypatch.setattr(
        render_bw, "get_render_bandwidth_usage", AsyncMock(return_value=_render())
    )
    monkeypatch.setattr(sources_mod, "last_snapshot", lambda: None)

    title, body, _ = await bw._view_handler(None, "render")

    assert title == "Render Usage"
    assert "**Month (UTC)** · 2026-12 · partial from 2026-11-02" in body
    assert "Used 3.950 GB" in body
    assert "**Today (UTC)** · 2026-12-01" in body
    assert "Used 512.400 MB" in body
    assert "Hourly points 337" in body
    assert "missing hours 2" in body
    # The governor is a different measurement and does not appear here.
    assert "Governor" not in body
    assert "admitted upload" not in body


@pytest.mark.asyncio
async def test_render_unavailable_does_not_invent_a_number(monkeypatch):
    monkeypatch.setattr(
        render_bw,
        "get_render_bandwidth_usage",
        AsyncMock(return_value={"available": False, "detail": "Render API returned HTTP 403."}),
    )
    monkeypatch.setattr(sources_mod, "last_snapshot", lambda: None)

    _, body, _ = await bw._view_handler(None, "render")

    assert "Render metric unavailable" in body
    assert "HTTP 403" in body
    assert "0 B" not in body


@pytest.mark.asyncio
async def test_render_failure_in_the_overview_does_not_hide_governor_usage(monkeypatch):
    monkeypatch.setattr(
        governor,
        "get_outbound_usage",
        AsyncMock(return_value={
            "available": True,
            "daily_period": "2026-12-01",
            "monthly_period": "2026-12",
            "daily_used_bytes": 12_000_000,
            "monthly_period": "2026-12",
            "monthly_used_bytes": 50_000_000,
            "daily_limit_bytes": 150_000_000,
            "monthly_limit_bytes": 4_000_000_000,
            "daily_remaining_bytes": 138_000_000,
            "monthly_remaining_bytes": 3_950_000_000,
            "state": "normal",
        }),
    )
    monkeypatch.setattr(
        render_bw,
        "get_render_bandwidth_usage",
        AsyncMock(return_value={"available": False, "detail": "Render API returned HTTP 403."}),
    )
    monkeypatch.setattr(attribution_mod, "snapshot", lambda: {"enabled": False})
    monkeypatch.setattr(sources_mod, "last_snapshot", lambda: None)

    _, body, _ = await bw._overview_handler(None, "")

    assert "Today 12.000 MB · Month 50.000 MB" in body
    assert "Unavailable — Render API returned HTTP 403." in body
    assert "not calculable" in body
