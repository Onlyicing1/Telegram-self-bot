"""Bandwidth panel — compact, category-based, read-only views.

The panel opens on a small overview and one button per category. Every
category is COLLAPSED by default: the overview never contains another
category's detail. A category opens only when its button is clicked, on the
same panel message, through the existing ``bandwidth_view`` child panel; its
``extra`` is the category key, so a stale or unknown key falls back to the
overview with an explicit notice instead of rendering something guessed.

Rendering budget: Telegram caps a media caption at 1024 characters and the
Appearance layer can deliver an eligible main page (Settings) as a PHOTO, so a
child panel is painted onto that same message as its caption. Every view here
is composed under ``CAPTION_SAFE_CHARS``; content beyond the budget is trimmed
at a line boundary with a visible marker, never silently dropped.

Read-only: this module reads the existing services and counters only. It adds
no network request, loop, scheduler, store or decision of its own, and it
never changes a limit, threshold, admission rule or transfer behaviour.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from backend.helper import symbols as sym
from backend.helper.panels import InlinePanelBuilder, register_action, register_panel
from backend.helper.styles import PRIMARY

logger = logging.getLogger(__name__)

PANEL_ID = "bandwidth"
VIEW_PANEL_ID = "bandwidth_view"
REFRESH_ACTION = "bandwidth_refresh"
TOGGLE_ACTION = "bandwidth_toggle"

#: Composed-text budget. Telegram's caption ceiling is 1024 characters; a
#: margin keeps the title, the markdown brackets and a trim marker inside it.
CAPTION_SAFE_CHARS = 900

_TRIM_MARKER = "… _trimmed to fit Telegram's caption limit._"

#: ``(key, button label)``. Order is the order the buttons are rendered in.
CATEGORIES: tuple[tuple[str, str], ...] = (
    ("controls", "Traffic Controls"),
    ("render", "Render Usage"),
    ("self", "Telegram Self Traffic"),
    ("helper", "Helper Traffic"),
    ("http", "HTTP Traffic"),
    ("governor", "Governor Accounting"),
    ("emergency", "Emergency Egress"),
    ("daily", "Daily Statistics"),
    ("monthly", "Monthly Statistics"),
    ("diagnostics", "Diagnostics"),
)

_CATEGORY_LABELS = dict(CATEGORIES)

_UTC_NOTE = "Periods use UTC: daily resets at 00:00 UTC, monthly on the 1st."


# ── formatting ──────────────────────────────────────────────────────────────


def _format_bytes(value) -> str:
    """Render a byte count in decimal units with useful precision."""
    try:
        count = max(0, int(value))
    except (TypeError, ValueError):
        return "—"
    if count >= 1_000_000_000:
        return f"{count / 1_000_000_000:.3f} GB"
    if count >= 1_000_000:
        return f"{count / 1_000_000:.3f} MB"
    if count >= 1_000:
        return f"{count / 1_000:.1f} KB"
    return f"{count} B"


def _percent(used, limit) -> str:
    try:
        used_i, limit_i = int(used), int(limit)
    except (TypeError, ValueError):
        return "—"
    if limit_i <= 0:
        return "—"
    return f"{used_i / limit_i * 100:.1f}%"


def _mib(value) -> str:
    """A byte count in MiB, as the containment configuration states it."""
    try:
        count = max(0, int(value))
    except (TypeError, ValueError):
        return "—"
    return f"{count / (1024 * 1024):.1f} MiB"


def _number(value) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "—"


def _period(value: Any, default: str = "—") -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text or default


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _age(value: Any) -> str:
    """A compact age of an ISO-8601 instant, or ``unknown``."""
    parsed = _parse_utc(value)
    if parsed is None:
        return "unknown"
    seconds = max(0, int((datetime.now(timezone.utc) - parsed).total_seconds()))
    if seconds < 90:
        return f"{seconds}s ago"
    if seconds < 5400:
        return f"{seconds // 60}m ago"
    return f"{seconds // 3600}h ago"


def _instant(value: Any) -> str:
    """``YYYY-MM-DD HH:MM UTC`` for an ISO instant, or ``—``."""
    parsed = _parse_utc(value)
    if parsed is None:
        return "—"
    return parsed.strftime("%Y-%m-%d %H:%M UTC")


def _compose(lines: list[str], *, title: str = "") -> str:
    """Join a body and enforce the caption-safe budget explicitly.

    The category views are written to fit; this is the hard boundary that makes
    "caption too long" impossible from this panel even when a value is longer
    than expected. Trimming happens at a line boundary and says so.
    """
    body = "\n".join(line for line in lines if line is not None)
    budget = CAPTION_SAFE_CHARS - len(title) - 8
    if len(body) <= budget:
        return body
    kept: list[str] = []
    used = 0
    for line in body.split("\n"):
        cost = len(line) + 1
        if used + cost > budget - len(_TRIM_MARKER) - 2:
            break
        kept.append(line)
        used += cost
    kept.append(_TRIM_MARKER)
    return "\n".join(kept)


# ── data access (existing services only) ────────────────────────────────────


async def _governor_usage() -> dict:
    from backend.services import outbound_bandwidth_service

    try:
        value = await outbound_bandwidth_service.get_outbound_usage()
        return value if isinstance(value, dict) else {"available": False, "detail": "unexpected accounting response"}
    except Exception as exc:  # noqa: BLE001 — never fabricate a reading
        return {
            "available": False,
            "detail": f"accounting read failed ({type(exc).__name__})",
        }


def _controls():
    from backend.services import optional_traffic_service

    return optional_traffic_service


def _control_enabled(key: str) -> bool:
    try:
        return _controls().is_enabled(key) is True
    except Exception:  # noqa: BLE001 — an unreadable control is OFF
        return False


async def _render_usage() -> dict:
    from backend.services import render_bandwidth_service

    if not _control_enabled("render_panel_reads"):
        return {
            "available": False,
            "disabled": True,
            "detail": "Optional traffic control 'Render panel metrics' is OFF.",
        }
    try:
        value = await render_bandwidth_service.get_render_bandwidth_usage()
        return value if isinstance(value, dict) else {"available": False, "detail": "unexpected Render response"}
    except Exception as exc:  # noqa: BLE001 — the two sources stay independent
        return {
            "available": False,
            "detail": f"Render metrics request failed ({type(exc).__name__})",
        }


def _policy_snapshot() -> dict:
    """The CACHED governor policy snapshot — this panel never refreshes it."""
    from backend.services import outbound_bandwidth_service

    try:
        value = outbound_bandwidth_service.get_policy_snapshot()
        return value if isinstance(value, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _attribution() -> dict:
    from backend.observability import egress_attribution

    try:
        value = egress_attribution.snapshot()
        return value if isinstance(value, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _sources_diagnostic() -> dict | None:
    from backend.services import render_bandwidth_sources_diagnostic

    try:
        return render_bandwidth_sources_diagnostic.last_snapshot()
    except Exception:  # noqa: BLE001
        return None


def _transport(snapshot: dict, key: str, month: bool = False) -> dict:
    field = "transport_month" if month else "transport"
    value = snapshot.get(field)
    if not isinstance(value, dict):
        return {}
    bucket = value.get(key)
    return bucket if isinstance(bucket, dict) else {}


def _payload_month(snapshot: dict, category: str) -> dict[str, int]:
    """Total one payload category's month fields across its labels."""
    totals = {"exact_payload_bytes": 0, "exact_inbound_bytes": 0, "operation_count": 0}
    categories = snapshot.get("month_categories")
    if not isinstance(categories, dict):
        return totals
    labels = categories.get(category)
    if not isinstance(labels, dict):
        return totals
    for bucket in labels.values():
        if not isinstance(bucket, dict):
            continue
        for field in totals:
            try:
                totals[field] += int(bucket.get(field) or 0)
            except (TypeError, ValueError):
                continue
    return totals


def _http_month(snapshot: dict) -> dict[str, Any]:
    """Every non-Telegram HTTP category, with its largest outbound labels."""
    out = inbound = operations = unmeasured = failed = 0
    labels: list[tuple[str, int]] = []
    categories = snapshot.get("month_categories")
    if isinstance(categories, dict):
        for category, buckets in categories.items():
            if not isinstance(category, str) or category.startswith("telegram_"):
                continue
            if not isinstance(buckets, dict):
                continue
            for label, bucket in buckets.items():
                if not isinstance(bucket, dict):
                    continue
                try:
                    sent = int(bucket.get("exact_payload_bytes") or 0)
                    out += sent
                    inbound += int(bucket.get("exact_inbound_bytes") or 0)
                    operations += int(bucket.get("operation_count") or 0)
                    unmeasured += int(bucket.get("unmeasured_operations") or 0)
                    failed += int(bucket.get("failed_operation_count") or 0)
                except (TypeError, ValueError):
                    continue
                if sent:
                    labels.append((str(label), sent))
    labels.sort(key=lambda item: item[1], reverse=True)
    return {
        "out": out,
        "in": inbound,
        "operations": operations,
        "unmeasured": unmeasured,
        "failed": failed,
        "top": labels[:3],
    }


def _difference(render: dict, governor: dict) -> str:
    """Render − governor, only when both sides describe the same UTC month."""
    if render.get("available") is not True or governor.get("available") is not True:
        return "not calculable (one source is unavailable)"
    if _period(render.get("monthly_period"), "") != _period(governor.get("monthly_period"), ""):
        return "not calculable (different UTC months)"
    try:
        value = int(render.get("monthly_used_bytes")) - int(governor.get("monthly_used_bytes"))
    except (TypeError, ValueError):
        return "not calculable (malformed value)"
    return _format_bytes(max(0, value))


def _daily_difference(render: dict, governor: dict) -> str:
    if render.get("available") is not True or governor.get("available") is not True:
        return "not calculable (one source is unavailable)"
    if _period(render.get("daily_period"), "") != _period(governor.get("daily_period"), ""):
        return "not calculable (different UTC days)"
    try:
        value = int(render.get("daily_used_bytes")) - int(governor.get("daily_used_bytes"))
    except (TypeError, ValueError):
        return "not calculable (malformed value)"
    return _format_bytes(max(0, value))


def _governor_lines(governor: dict) -> list[str]:
    if governor.get("available", True) is False:
        return [
            f"{sym.STATE_WARNING} **Governor accounting unavailable**",
            str(governor.get("detail") or "the stored accounting state could not be read."),
            "_No usage figure is shown: an unreadable state is not a real zero._",
        ]
    state = str(governor.get("state") or "normal")
    label = {"normal": "Normal", "near_limit": "Near limit", "exhausted": "Exhausted"}.get(
        state, state
    )
    return [
        f"**Today (UTC)** · {_period(governor.get('daily_period'))}",
        f"Used {_format_bytes(governor.get('daily_used_bytes'))} "
        f"of {_format_bytes(governor.get('daily_limit_bytes'))}",
        f"Remaining {_format_bytes(governor.get('daily_remaining_bytes'))}",
        "",
        f"**This month (UTC)** · {_period(governor.get('monthly_period'))}",
        f"Used {_format_bytes(governor.get('monthly_used_bytes'))} "
        f"of {_format_bytes(governor.get('monthly_limit_bytes'))}",
        f"Remaining {_format_bytes(governor.get('monthly_remaining_bytes'))}",
        f"State {label}",
    ]


def _render_lines(render: dict) -> list[str]:
    if render.get("disabled") is True:
        return [
            f"{sym.OP_PAUSE} **Render metric reads are OFF**",
            str(render.get("detail") or "optional traffic control is OFF."),
            "_Enable it in Traffic Controls; the governor's own policy read is "
            "never gated._",
        ]
    if render.get("available") is not True:
        return [
            f"{sym.STATE_WARNING} **Render metric unavailable**",
            str(render.get("detail") or "Render returned no verifiable metric."),
            "_No Render figure is inferred when the API response is unavailable._",
        ]
    month = _period(render.get("monthly_period"))
    if render.get("monthly_is_partial") is True:
        start = _period(render.get("monthly_coverage_start"), "").split("T", 1)[0]
        month = f"{month} · partial from {start or '—'}"
    return [
        f"**Month (UTC)** · {month}",
        f"Used {_format_bytes(render.get('monthly_used_bytes'))}",
        f"**Today (UTC)** · {_period(render.get('daily_period'))}",
        f"Used {_format_bytes(render.get('daily_used_bytes'))}",
        "",
        f"Latest point {_instant(render.get('latest_data_at'))} "
        f"({_age(render.get('latest_data_at'))})",
        f"Hourly points {_number(render.get('data_points'))} · "
        f"missing hours {_number(render.get('missing_hours'))}",
    ]


# ── views ───────────────────────────────────────────────────────────────────


def _menu_buttons() -> list:
    builder = InlinePanelBuilder()
    for key, label in CATEGORIES:
        builder.add_row(label, f"panel:{VIEW_PANEL_ID}:{key}", PRIMARY)
    builder.add_row(
        sym.label(sym.OP_REFRESH, "Refresh"), f"action:{REFRESH_ACTION}:overview", PRIMARY
    )
    return builder.build()


async def _overview(notice: str = "") -> tuple[str, str, list]:
    governor = await _governor_usage()
    render = await _render_usage()
    attribution = _attribution()

    lines: list[str] = []
    if render.get("available") is True:
        lines.extend([
            f"**Render platform** · {_period(render.get('monthly_period'))}",
            f"Today {_format_bytes(render.get('daily_used_bytes'))} · "
            f"Month {_format_bytes(render.get('monthly_used_bytes'))}",
            f"Freshness {_age(render.get('latest_data_at'))} "
            f"({_instant(render.get('latest_data_at'))})",
        ])
    else:
        lines.extend([
            "**Render platform**",
            f"{sym.STATE_WARNING} Unavailable — {render.get('detail') or 'no metric returned'}",
        ])

    lines.append("")
    if governor.get("available", True) is not False:
        lines.extend([
            f"**Governor (tracked uploads)** · {_period(governor.get('monthly_period'))}",
            f"Today {_format_bytes(governor.get('daily_used_bytes'))} · "
            f"Month {_format_bytes(governor.get('monthly_used_bytes'))}",
        ])
    else:
        lines.extend([
            "**Governor (tracked uploads)**",
            f"{sym.STATE_WARNING} Unavailable — {governor.get('detail') or 'state unreadable'}",
        ])

    lines.extend([
        "",
        f"**Monthly difference (Render − governor):** {_difference(render, governor)}",
        "",
        f"**Attributed counters:** {'ON' if attribution.get('enabled') else 'OFF'}",
        f"**Optional traffic:** {_controls().summary().get('enabled', 0)} of "
        f"{_controls().summary().get('total', 0)} controls ON (default OFF)",
        f"**Period:** {_period(governor.get('monthly_period') or render.get('monthly_period'))} (UTC)",
        "",
        "_Different measurements: Render bills all service egress; the governor "
        "tracks admitted upload payloads only. They are shown side by side, never "
        "summed. Tap a category to inspect it._",
        _UTC_NOTE,
    ])
    if notice:
        lines.extend(["", notice])
    title = "Bandwidth"
    return title, _compose(lines, title=title), _menu_buttons()


async def _render_view() -> tuple[str, str, list]:
    render = await _render_usage()
    sources = _sources_diagnostic()
    lines = _render_lines(render)
    lines.extend(["", "**Traffic sources** (opt-in diagnostic)"])
    if isinstance(sources, dict) and sources.get("ran"):
        if sources.get("ok") is True:
            window = (
                f"{_period(sources.get('window_start'), '?')[:10]} → "
                f"{_period(sources.get('window_end'), '?')[:10]}"
            )
            parts = []
            for name in ("http", "nat", "websocket", "privatelink"):
                series = (sources.get("sources") or {}).get(name)
                if isinstance(series, dict):
                    parts.append(f"{name} {_format_bytes(series.get('bytes_total'))}")
            lines.extend([
                f"Window {window}",
                " · ".join(parts) if parts else "No source series returned.",
                f"Hours with data {_number(sources.get('hours_with_any_data'))} · "
                f"missing {_number(sources.get('missing_hours'))} · "
                "parts match total "
                + (
                    "yes" if sources.get("parts_match_total") is True
                    else "no" if sources.get("parts_match_total") is False
                    else "—"
                ),
            ])
        else:
            lines.append(
                f"{sym.STATE_WARNING} Last run failed — {sources.get('reason') or 'unknown'}"
            )
    else:
        lines.append(
            "Not collected. Enable `RENDER_BANDWIDTH_SOURCES_DIAGNOSTIC=1` to split "
            "Render egress into http / nat / websocket / privatelink."
        )
    lines.extend(["", "Render publishes hourly points with about a one-hour delay."])
    title = "Render Usage"
    return title, _compose(lines, title=title), _with_toggle(
        _refresh_button("render"), ("render_panel_reads", "render_sources_diagnostic")
    )


async def _self_view() -> tuple[str, str, list]:
    snapshot = _attribution()
    transport = _transport(snapshot, "telegram_self_transport", month=True)
    media = _payload_month(snapshot, "telegram_self_upload")
    downloads = _payload_month(snapshot, "telegram_download")
    lines = [
        f"**Telegram self client** · {_period(snapshot.get('month'))} (UTC)",
        f"Attribution {'ON' if snapshot.get('enabled') else 'OFF'}"
        + ("" if snapshot.get("enabled") else " (`RENDER_EGRESS_ATTRIBUTION=1`)"),
        "",
        f"Transport out {_format_bytes(transport.get('outbound_bytes'))} · "
        f"in {_format_bytes(transport.get('inbound_bytes'))}",
        f"Send ops {_number(transport.get('send_operations'))} · "
        f"recv ops {_number(transport.get('recv_operations'))} · "
        f"connections {_number(transport.get('connections'))}",
        "",
        f"Media payload out {_format_bytes(media.get('exact_payload_bytes'))} "
        f"({_number(media.get('operation_count'))} uploads)",
        f"Download payload in {_format_bytes(downloads.get('exact_inbound_bytes'))}",
        "",
        "_Media payload is a labelled subset of transport bytes, never added to it._",
        "_Transport counts framed MTProto only; TCP/TLS/DNS/retransmits are excluded._",
        "_Counters are process-scoped and reset on restart._",
    ]
    title = "Telegram Self Traffic"
    return title, _compose(lines, title=title), _refresh_button("self")


async def _helper_view() -> tuple[str, str, list]:
    snapshot = _attribution()
    transport = _transport(snapshot, "telegram_helper_transport", month=True)
    payload = _payload_month(snapshot, "telegram_helper")
    lines = [
        f"**Helper bot** · {_period(snapshot.get('month'))} (UTC)",
        f"Attribution {'ON' if snapshot.get('enabled') else 'OFF'}",
        "",
        f"Transport out {_format_bytes(transport.get('outbound_bytes'))} · "
        f"in {_format_bytes(transport.get('inbound_bytes'))}",
        f"Send ops {_number(transport.get('send_operations'))} · "
        f"recv ops {_number(transport.get('recv_operations'))}",
        f"Attributed helper payload out {_format_bytes(payload.get('exact_payload_bytes'))}",
        "",
        "_Zero means no counted helper traffic in this process, or attribution is OFF; "
        "the panel cannot distinguish those two states._",
        "_Counters reset on restart; MTProto framing only._",
    ]
    title = "Helper Traffic"
    return title, _compose(lines, title=title), _refresh_button("helper")


async def _http_view() -> tuple[str, str, list]:
    snapshot = _attribution()
    http = _http_month(snapshot)
    lines = [
        f"**HTTP bodies** · {_period(snapshot.get('month'))} (UTC)",
        f"Attribution {'ON' if snapshot.get('enabled') else 'OFF'}",
        "",
        f"Outbound {_format_bytes(http['out'])} over {_number(http['operations'])} requests",
        f"Inbound {_format_bytes(http['in'])} (not egress)",
        f"Unmeasured {_number(http['unmeasured'])} · failed {_number(http['failed'])}",
    ]
    if http["top"]:
        lines.extend(["", "**Largest outbound labels**"])
        lines.extend(f"{label} {_format_bytes(size)}" for label, size in http["top"])
    lines.extend([
        "",
        "_Request bodies are exact Content-Length values; HTTP headers, TLS and "
        "TCP are excluded. Inbound bytes are never added to outbound._",
        "_Covers Supabase, AI/STT/TTS providers and the Render metrics request; "
        "it does not cover FastAPI RESPONSES served to browsers._",
    ])
    title = "HTTP Traffic"
    return title, _compose(lines, title=title), _with_toggle(
        _refresh_button("http"), ("provider_catalog_requests",)
    )


async def _governor_view() -> tuple[str, str, list]:
    governor = await _governor_usage()
    policy = _policy_snapshot()
    lines = _governor_lines(governor)
    lines.extend(["", "**Policy observation (cached)**"])
    if policy:
        lines.extend([
            f"Tier {_period(policy.get('tier'))}% · "
            f"Effective month {_format_bytes(policy.get('effective_monthly_bytes'))}",
            f"Floor {_format_bytes(policy.get('policy_floor_bytes'))} · "
            f"Trusted {'yes' if policy.get('trusted') else 'no'}",
            f"Measurement {_period(policy.get('measurement_status'))} · "
            f"checked {_instant(policy.get('checked_at'))}",
        ])
        if policy.get("trusted") is not True and policy.get("detail"):
            lines.append(str(policy.get("detail")))
    else:
        lines.append("No cached policy snapshot is available.")
    lines.extend([
        "",
        "_The governor is an admission ledger for governed uploads, not a network "
        "meter; every ungoverned byte is outside it._",
    ])
    title = "Governor Accounting"
    return title, _compose(lines, title=title), _refresh_button("governor")


async def _emergency_view() -> tuple[str, str, list]:
    """The real emergency egress containment status, read-only."""
    from backend.services import egress_emergency

    governor = await _governor_usage()
    try:
        status = await egress_emergency.get_status(usage=governor)
        status = status if isinstance(status, dict) else {"valid": False, "error": "unexpected containment status"}
    except Exception as exc:  # noqa: BLE001 — never fabricate a state
        status = {
            "valid": False,
            "error": f"containment status read failed ({type(exc).__name__})",
        }

    if status.get("valid") is False:
        lines = [
            f"{sym.STATE_WARNING} **Misconfigured — governed transfers are refused**",
            str(status.get("error") or "The containment configuration could not be read."),
            "",
            "_Nothing was changed by opening this view._",
        ]
        title = "Emergency Egress"
        return title, _compose(lines, title=title), _refresh_button("emergency")

    limits = status.get("limits") or {}
    process = status.get("process") or {}
    usage = status.get("usage") or {}
    max_transfer = limits.get("max_transfer_bytes")
    daily_cap = limits.get("daily_cap_bytes")
    max_concurrent = int(limits.get("max_concurrent") or 0)
    active = int(process.get("active") or 0)
    inflight = int(process.get("inflight_bytes") or 0)
    mode = "ON" if status.get("enabled") else "OFF"

    lines = [
        f"**Mode:** {mode} · a change requires a restart/redeploy",
        "**Single-transfer limit:** "
        + (_mib(max_transfer) if max_transfer else "existing per-path limit only"),
        f"**Concurrent transfers:** {active} active of {max_concurrent} "
        f"(peak {int(process.get('peak_active') or 0)})",
        "**Accounting:** " + ("trusted" if usage.get("available") else "unavailable"),
    ]
    if inflight:
        lines.append(f"**In-flight:** {_format_bytes(inflight)}")
    if daily_cap:
        used = int(usage.get("daily_used_bytes") or 0)
        remaining = usage.get("daily_remaining_bytes")
        line = (
            "**Daily governed cap:** "
            f"used {_format_bytes(used)} of {_format_bytes(daily_cap)}"
        )
        if remaining is not None:
            line += f" · remaining {_format_bytes(remaining)}"
        lines.append(line)

    allowed = status.get("transfers_allowed") is True
    large_allowed = status.get("large_transfers_allowed") is True
    if not allowed:
        line = f"refused ({status.get('refusal_reason') or 'unavailable'})"
    elif not large_allowed:
        large_min = limits.get("large_transfer_min_bytes")
        line = (
            f"allowed below {_mib(large_min)} · large transfers refused "
            "(large upload already in flight)"
        )
    else:
        line = "allowed"
    lines.extend([
        f"**New governed transfers:** {line}",
        "**Since restart:** "
        f"{int(process.get('admitted') or 0)} admitted · "
        f"{int(process.get('refused') or 0)} refused"
        + (f" · last {process.get('last_refusal')}" if process.get("last_refusal") else ""),
        "",
        "_Status comes from the existing containment service; this view changes "
        "no threshold, limit or admission rule._",
    ])
    title = "Emergency Egress"
    return title, _compose(lines, title=title), _refresh_button("emergency")


async def _daily_view() -> tuple[str, str, list]:
    governor = await _governor_usage()
    render = await _render_usage()
    lines = [f"**Daily (UTC)** · {_period(governor.get('daily_period') or render.get('daily_period'))}", ""]
    if governor.get("available", True) is not False:
        lines.extend([
            "**Governor tracked**",
            f"Used {_format_bytes(governor.get('daily_used_bytes'))} of "
            f"{_format_bytes(governor.get('daily_limit_bytes'))} "
            f"({_percent(governor.get('daily_used_bytes'), governor.get('daily_limit_bytes'))})",
            f"Remaining {_format_bytes(governor.get('daily_remaining_bytes'))}",
        ])
    else:
        lines.extend(["**Governor tracked**", f"{sym.STATE_WARNING} Unavailable"])
    lines.append("")
    if render.get("available") is True:
        lines.extend([
            "**Render platform**",
            f"Used {_format_bytes(render.get('daily_used_bytes'))}",
        ])
    else:
        lines.extend(["**Render platform**", f"{sym.STATE_WARNING} Unavailable"])
    lines.extend([
        "",
        f"**Difference today:** {_daily_difference(render, governor)}",
        "_Render's hourly points lag, so today's difference is not final._",
    ])
    title = "Daily Statistics"
    return title, _compose(lines, title=title), _refresh_button("daily")


async def _monthly_view() -> tuple[str, str, list]:
    governor = await _governor_usage()
    render = await _render_usage()
    policy = _policy_snapshot()
    lines = [f"**Monthly (UTC)** · {_period(governor.get('monthly_period') or render.get('monthly_period'))}", ""]
    if governor.get("available", True) is not False:
        lines.extend([
            "**Governor tracked**",
            f"Used {_format_bytes(governor.get('monthly_used_bytes'))} of "
            f"{_format_bytes(governor.get('monthly_limit_bytes'))} "
            f"({_percent(governor.get('monthly_used_bytes'), governor.get('monthly_limit_bytes'))})",
            f"Remaining {_format_bytes(governor.get('monthly_remaining_bytes'))}",
        ])
    else:
        lines.extend(["**Governor tracked**", f"{sym.STATE_WARNING} Unavailable"])
    lines.append("")
    if render.get("available") is True:
        coverage = ""
        if render.get("monthly_days_covered") is not None:
            coverage = (
                f" · {_number(render.get('monthly_days_covered'))}/"
                f"{_number(render.get('monthly_month_days'))} days covered"
            )
        lines.extend([
            "**Render platform**",
            f"Used {_format_bytes(render.get('monthly_used_bytes'))}{coverage}",
        ])
    else:
        lines.extend(["**Render platform**", f"{sym.STATE_WARNING} Unavailable"])
    lines.extend([
        "",
        f"**Difference (Render − governor):** {_difference(render, governor)}",
        f"Policy tier {_period(policy.get('tier', governor.get('policy_tier')))}% · "
        f"floor {_format_bytes(policy.get('policy_floor_bytes', governor.get('policy_floor_bytes')))}",
    ])
    if render.get("monthly_is_partial") is True:
        lines.append("_Render monthly coverage is partial; its total cannot be final._")
    title = "Monthly Statistics"
    return title, _compose(lines, title=title), _refresh_button("monthly")


async def _diagnostics_view() -> tuple[str, str, list]:
    snapshot = _attribution()
    render = await _render_usage()
    sources = _sources_diagnostic()
    totals = snapshot.get("month_totals") if isinstance(snapshot.get("month_totals"), dict) else {}
    transport = snapshot.get("transport_month_totals")
    transport_bytes = 0
    if isinstance(transport, dict):
        try:
            transport_bytes = int(transport.get("outbound_bytes") or 0)
        except (TypeError, ValueError):
            transport_bytes = 0
    http = _http_month(snapshot)
    attributed = transport_bytes + http["out"]
    residual = "requires attribution ON and a same-month Render total"
    if snapshot.get("enabled") and render.get("available") is True:
        try:
            residual = _format_bytes(
                max(0, int(render.get("monthly_used_bytes")) - int(attributed))
            )
        except (TypeError, ValueError):
            residual = "not calculable (malformed value)"
    lines = [
        f"**Attribution:** {'ON' if snapshot.get('enabled') else 'OFF'} · "
        "counters are process-scoped and reset on restart",
        f"**Window start:** {_instant(snapshot.get('window_started_utc'))}",
        "",
        f"Attributed this month: transport {_format_bytes(transport_bytes)} + HTTP "
        f"{_format_bytes(http['out'])}",
        f"**Residual (Render − attributed):** {residual}",
        "",
        f"Unmeasured ops {_number(totals.get('unmeasured_operations'))} · "
        f"unmeasured inbound {_number(totals.get('unmeasured_inbound_operations'))}",
        f"Failed ops {_number(totals.get('failed_operation_count'))} · "
        f"incomplete inbound streams {_number(totals.get('incomplete_inbound_streams'))}",
        f"Measurement failures {_number(snapshot.get('measurement_failures'))}",
        "",
        "**Why exact attribution is incomplete**",
        "Transport excludes TCP, TLS, DNS and retransmissions; HTTP excludes "
        "headers and FastAPI responses served to browsers.",
        "Render exposes only trafficSource classes, so it cannot name a "
        "destination.",
        f"Sources diagnostic: "
        + ("last run OK" if isinstance(sources, dict) and sources.get("ok") else
           ("last run failed" if isinstance(sources, dict) and sources.get("ran") else "off")),
        "_The governor is an admission ledger, not a meter._",
    ]
    title = "Diagnostics"
    return title, _compose(lines, title=title), _with_toggle(
        _refresh_button("diagnostics"),
        ("render_sources_diagnostic", "render_panel_reads"),
    )


async def _controls_view(notice: str = "") -> tuple[str, str, list]:
    """Every optional outbound category, its live state and its switch."""
    data = _controls().summary()
    rows = data.get("controls") or []
    lines = [
        "**Optional outbound traffic**",
        f"Enabled {int(data.get('enabled') or 0)} of {int(data.get('total') or 0)}. "
        "Every control starts OFF and only an explicit toggle enables one.",
    ]
    if data.get("store_readable") is False:
        lines.append(
            f"{sym.STATE_WARNING} The stored state is unreadable, so every optional "
            "control is treated as OFF."
        )
    if notice:
        lines.extend(["", notice])
    lines.append("")
    for row in rows:
        enabled = bool(row.get("enabled"))
        glyph = sym.STATE_ACTIVE if enabled else sym.OP_STOP
        state = "ON" if enabled else "OFF"
        line = f"{glyph} **{state}** {row.get('label')} — {row.get('detail')}"
        if row.get("requires_env"):
            line += f" Needs `{row['requires_env']}`."
        if row.get("switch") != "runtime":
            line += " Switched in Appearance."
        lines.append(line)
    lines.extend([
        "",
        "_Essential traffic is never controlled here: Telegram sessions, "
        "keepalive, heartbeat, supervisor, dispatcher, governor and egress guard._",
    ])
    title = "Traffic Controls"
    return title, _compose(lines, title=title), _controls_buttons()


def _controls_buttons() -> list:
    builder = InlinePanelBuilder()
    rows: list = []
    for row in _controls().snapshot():
        if row.get("switch") != "runtime":
            continue
        enabled = bool(row.get("enabled"))
        glyph = sym.OP_PAUSE if enabled else sym.OP_RESUME
        action = "Turn OFF" if enabled else "Turn ON"
        rows.append((sym.label(glyph, f"{action} · {row.get('label')}"),
                     f"action:{TOGGLE_ACTION}:{row.get('key')}"))
    for label, data in rows:
        builder.add_row(label, data, PRIMARY)
    builder.add_row(
        sym.label(sym.OP_REFRESH, "Refresh"), f"action:{REFRESH_ACTION}:controls", PRIMARY
    )
    return builder.build()


def _toggle_button(key: str) -> list:
    builder = InlinePanelBuilder()
    row = next((item for item in _controls().snapshot() if item.get("key") == key), None)
    if row is None or row.get("switch") != "runtime":
        return []
    enabled = bool(row.get("enabled"))
    glyph = sym.OP_PAUSE if enabled else sym.OP_RESUME
    action = "Turn OFF" if enabled else "Turn ON"
    builder.add_row(
        sym.label(glyph, f"{action} · {row.get('label')}"),
        f"action:{TOGGLE_ACTION}:{key}",
        PRIMARY,
    )
    return builder.build()


def _with_toggle(rows: list, keys: tuple[str, ...]) -> list:
    output = list(rows)
    for key in keys:
        output.extend(_toggle_button(key))
    return output


async def _toggle_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """Flip exactly one optional control and persist it before reporting."""
    module = _controls()
    key = (extra or "").strip()
    row = next((item for item in module.snapshot() if item.get("key") == key), None)
    if row is None:
        return await _controls_view(
            notice=f"{sym.STATE_WARNING} Unknown optional traffic control; nothing changed."
        )
    if row.get("switch") != "runtime":
        return await _controls_view(
            notice=(
                f"{sym.STATE_WARNING} {row.get('label')} is switched in its own panel; "
                "nothing changed here."
            )
        )
    desired = not bool(row.get("enabled"))
    written, detail = await module.set_enabled(key, desired)
    if not written:
        return await _controls_view(
            notice=(
                f"{sym.STATE_WARNING} Could not save: {detail} "
                f"{row.get('label')} stays {'ON' if row.get('enabled') else 'OFF'}."
            )
        )
    state = "ON" if module.is_enabled(key) else "OFF"
    return await _controls_view(
        notice=f"{sym.STATE_COMPLETED} {row.get('label')} is now {state}."
    )


_VIEWS = {
    "controls": _controls_view,
    "render": _render_view,
    "self": _self_view,
    "helper": _helper_view,
    "http": _http_view,
    "governor": _governor_view,
    "emergency": _emergency_view,
    "daily": _daily_view,
    "monthly": _monthly_view,
    "diagnostics": _diagnostics_view,
}


def _refresh_button(category: str) -> list:
    builder = InlinePanelBuilder()
    builder.add_row(
        sym.label(sym.OP_REFRESH, "Refresh"),
        f"action:{REFRESH_ACTION}:{category}",
        PRIMARY,
    )
    return builder.build()


async def _build_view(category: str, *, notice: str = "") -> tuple[str, str, list]:
    """Render one category view, or the overview for an unknown/stale key."""
    view = _VIEWS.get((category or "").strip())
    if view is None:
        stale = (
            f"{sym.STATE_WARNING} That category is no longer available; showing the menu."
            if category.strip()
            else ""
        )
        return await _overview(notice=notice or stale)
    body = await view()
    if not notice:
        return body
    title, text, buttons = body
    return title, _compose([text, "", notice], title=title), buttons


async def _overview_handler(event, extra: str) -> tuple[str, str, list] | None:
    return await _overview()


async def _view_handler(event, extra: str) -> tuple[str, str, list] | None:
    return await _build_view(extra)


async def _refresh_action(event, extra: str, chat_id: int) -> tuple[str, str, list] | None:
    """Re-read the SELECTED view only; this never expands another category."""
    category = (extra or "").strip()
    notice = f"{sym.OP_REFRESH} Refreshed from the existing services."
    if category in ("", "overview"):
        return await _overview(notice=notice)
    return await _build_view(category, notice=notice)


def register_panels() -> None:
    register_panel(PANEL_ID, _overview_handler, parent="settings", title="Bandwidth")
    register_panel(
        VIEW_PANEL_ID, _view_handler, parent=PANEL_ID, title="Bandwidth category",
    )
    register_action(REFRESH_ACTION, _refresh_action)
    register_action(TOGGLE_ACTION, _toggle_action)
