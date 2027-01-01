"""Opt-in read-only diagnostic: Render bandwidth split by traffic source.

Disabled unless ``RENDER_BANDWIDTH_SOURCES_DIAGNOSTIC`` is exactly ``1``.  It
queries ``/v1/metrics/bandwidth-sources`` only for the Render-injected
``RENDER_SERVICE_ID``: one bounded GET at startup and at most one every six
hours from the existing heartbeat.  It writes nothing and never logs the API
key, the Authorization header, raw headers, or the raw response body.

``run_if_enabled()`` without a ``now`` argument keeps the fixed forensic
window used by the original investigation.  The lifecycle call passes ``now``
and therefore measures the current UTC month, which is the window that can be
reconciled with the monthly policy.  Retained because a hardcoded past week
would silently stop returning source data after Render's 30-day lookback.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

import httpx

from backend.observability import egress_attribution as egress

logger = logging.getLogger(__name__)

ENABLE_ENV = "RENDER_BANDWIDTH_SOURCES_DIAGNOSTIC"
_API_URL = "https://api.render.com/v1/metrics/bandwidth-sources"
_TIMEOUT = httpx.Timeout(8.0, connect=3.0)
_MAX_RESPONSE_BYTES = 512 * 1024
_HOURLY_LOG_CHUNK = 24
_WINDOW_START = datetime(2026, 11, 7, 0, 0, tzinfo=timezone.utc)
_WINDOW_END = datetime(2026, 11, 13, 0, 0, tzinfo=timezone.utc)
_EXPECTED_HOURS = int((_WINDOW_END - _WINDOW_START).total_seconds() // 3600)
_TRAFFIC_SOURCES = ("total", "http", "websocket", "nat", "privatelink")
_PART_SOURCES = ("http", "websocket", "nat", "privatelink")
_RUN_INTERVAL_SECONDS = 6 * 60 * 60
_last_run: float = 0.0
_UNIT_BYTES = {
    "b": Decimal(1),
    "byte": Decimal(1),
    "bytes": Decimal(1),
    "kb": Decimal(1_000),
    "mb": Decimal(1_000_000),
    "gb": Decimal(1_000_000_000),
    "tb": Decimal(1_000_000_000_000),
}


class _PayloadError(ValueError):
    """A sanitized, fixed-vocabulary parse failure."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def is_enabled() -> bool:
    """The diagnostic runs only for the exact opt-in value ``1``."""
    return os.getenv(ENABLE_ENV) == "1"


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _failed(reason: str, *, service_id: str = "", http_status: int | None = None):
    return {
        "ran": True,
        "ok": False,
        "reason": reason,
        "service_id": service_id,
        "http_status": http_status,
    }


def _parse_timestamp(value: Any) -> datetime:
    if isinstance(value, bool) or value is None:
        raise ValueError("invalid timestamp")
    if isinstance(value, (int, float)):
        seconds = float(value)
        if not math.isfinite(seconds):
            raise ValueError("invalid timestamp")
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError) as exc:
            raise ValueError("invalid timestamp") from exc
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("invalid timestamp")
        try:
            seconds = float(text)
        except ValueError:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError("timestamp has no timezone")
            return parsed.astimezone(timezone.utc)
        if not math.isfinite(seconds):
            raise ValueError("invalid timestamp")
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc)
        except (OverflowError, OSError) as exc:
            raise ValueError("invalid timestamp") from exc
    raise ValueError("invalid timestamp")


def _parse_value(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        raise ValueError("invalid value")
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        number = float(value.strip())
    else:
        raise ValueError("invalid value")
    if not math.isfinite(number) or number < 0:
        raise ValueError("invalid value")
    return number


def _labels(entry: dict[str, Any]) -> dict[str, Any]:
    """Read either Render metrics label representation.

    The public schema documents ``{resource, trafficSource}``. The existing
    metrics client (``/metrics/bandwidth``) reads a list of ``{field, value}``
    pairs, so both are normalized here. Unknown fields are ignored; duplicate
    fields are malformed.
    """
    raw = entry.get("labels")
    if isinstance(raw, dict):
        return dict(raw)
    if not isinstance(raw, list):
        raise _PayloadError("malformed_series")
    labels: dict[str, Any] = {}
    for label in raw:
        if not isinstance(label, dict):
            raise _PayloadError("malformed_series")
        field = label.get("field")
        value = label.get("value")
        if not isinstance(field, str) or not field.strip():
            raise _PayloadError("malformed_series")
        if not isinstance(value, str):
            raise _PayloadError("malformed_series")
        name = field.strip()
        if name in labels:
            raise _PayloadError("malformed_series")
        labels[name] = value
    return labels


def _parse_series(
    entry: Any,
    *,
    service_id: str,
    window_start: datetime = _WINDOW_START,
    window_end: datetime = _WINDOW_END,
    expected_hours: int = _EXPECTED_HOURS,
) -> tuple[str, dict[str, Any]]:
    if not isinstance(entry, dict):
        raise _PayloadError("malformed_series")
    labels = _labels(entry)
    resource = labels.get("resource")
    service = labels.get("service")
    if resource is not None and service is not None and resource != service:
        raise _PayloadError("resource_mismatch")
    resource_value = resource if resource is not None else service
    if not isinstance(resource_value, str) or not resource_value.strip():
        raise _PayloadError("malformed_series")
    if resource_value != service_id:
        raise _PayloadError("resource_mismatch")
    source = labels.get("trafficSource")
    if not isinstance(source, str) or not source.strip():
        raise _PayloadError("malformed_series")
    source = source.strip()

    values = entry.get("values")
    if not isinstance(values, list):
        raise _PayloadError("malformed_series")

    raw_unit = entry.get("unit")
    if raw_unit is None or (isinstance(raw_unit, str) and not raw_unit.strip()):
        unit, multiplier, unit_assumed, unit_supported = (
            "unspecified",
            Decimal(1),
            True,
            True,
        )
    else:
        unit = str(raw_unit).strip().casefold()
        multiplier = _UNIT_BYTES.get(unit)
        unit_assumed = False
        unit_supported = multiplier is not None

    hourly: list[tuple[datetime, float]] = []
    buckets: set[int] = set()
    seen: set[datetime] = set()
    outside_window = 0
    raw_total = Decimal(0)
    for point in values:
        if not isinstance(point, dict):
            raise _PayloadError("malformed_datapoint")
        try:
            observed_at = _parse_timestamp(point.get("timestamp"))
        except (ValueError, TypeError):
            raise _PayloadError("invalid_timestamp")
        try:
            amount = _parse_value(point.get("value"))
        except (ValueError, TypeError):
            raise _PayloadError("invalid_value")
        if observed_at in seen:
            raise _PayloadError("duplicate_timestamp")
        seen.add(observed_at)
        if not (window_start <= observed_at < window_end):
            outside_window += 1
            continue
        buckets.add(int((observed_at - window_start).total_seconds() // 3600))
        hourly.append((observed_at, amount))
        raw_total += Decimal(str(amount))

    bytes_total: int | None = None
    mb_total: float | None = None
    gb_total: float | None = None
    if unit_supported and multiplier is not None:
        bytes_total = int(
            (raw_total * multiplier).to_integral_value(rounding=ROUND_HALF_UP)
        )
        mb_total = round(bytes_total / 1_000_000, 6)
        gb_total = round(bytes_total / 1_000_000_000, 9)

    hourly.sort(key=lambda item: item[0])
    return source, {
        "unit": unit,
        "unit_assumed_bytes": unit_assumed,
        "unit_supported": unit_supported,
        "points": len(hourly),
        "has_data": bool(hourly),
        "outside_window_points": outside_window,
        "missing_hours": max(0, expected_hours - len(buckets)),
        "raw_total": float(raw_total),
        "bytes_total": bytes_total,
        "mb_total": mb_total,
        "gb_total": gb_total,
        "hourly": [(item[0], item[1]) for item in hourly],
        "_buckets": buckets,
    }


def _series_entries(payload: Any) -> list[Any]:
    """Return the series list from either accepted top-level shape.

    The published schema wraps series in ``{"data": [...]}``. The existing
    metrics client consumes the bare array form. A 200 response in any other
    shape is not guessed at.
    """
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            return data
    raise _PayloadError("unexpected_payload")


def _parse_payload(
    payload: Any,
    *,
    service_id: str,
    window_start: datetime = _WINDOW_START,
    window_end: datetime = _WINDOW_END,
    expected_hours: int = _EXPECTED_HOURS,
) -> dict[str, Any]:
    try:
        data = _series_entries(payload)
    except _PayloadError as exc:
        return _failed(exc.reason, service_id=service_id)
    if not data:
        return _failed("no_data", service_id=service_id)

    sources: dict[str, dict[str, Any]] = {}
    for entry in data:
        try:
            source, parsed = _parse_series(
                entry,
                service_id=service_id,
                window_start=window_start,
                window_end=window_end,
                expected_hours=expected_hours,
            )
        except _PayloadError as exc:
            return _failed(exc.reason, service_id=service_id)
        if source in sources:
            return _failed("duplicate_traffic_source", service_id=service_id)
        sources[source] = parsed

    if sum(series["points"] for series in sources.values()) == 0:
        return _failed("no_data", service_id=service_id)

    bucket_union: set[int] = set()
    for series in sources.values():
        bucket_union.update(series.pop("_buckets"))

    parts_present = [name for name in _PART_SOURCES if name in sources]
    total_present = "total" in sources
    total_raw = sources["total"]["raw_total"] if total_present else None
    parts_sum_raw = (
        sum(sources[name]["raw_total"] for name in parts_present)
        if parts_present
        else None
    )
    mixed_units = len({series["unit"] for series in sources.values()}) > 1
    if total_raw is None or parts_sum_raw is None or mixed_units:
        parts_match: bool | None = None
    else:
        tolerance = max(1.0, abs(total_raw) * 0.005)
        parts_match = abs(parts_sum_raw - total_raw) <= tolerance

    hours_with_any_data = len(bucket_union)
    return {
        "ran": True,
        "ok": True,
        "reason": "",
        "service_id": service_id,
        "window_start": _iso(window_start),
        "window_end": _iso(window_end),
        "expected_hours": expected_hours,
        "declared_series": len(data),
        "series_count": len(sources),
        "hours_with_any_data": hours_with_any_data,
        "missing_hours": max(0, expected_hours - hours_with_any_data),
        "total_present": total_present,
        "parts_present": parts_present,
        "parts_sum_raw": parts_sum_raw,
        "total_raw": total_raw,
        "parts_match_total": parts_match,
        "mixed_units": mixed_units,
        "unexpected_sources": sorted(set(sources) - set(_TRAFFIC_SOURCES)),
        "sources": sources,
    }


async def _fetch(api_key: str, params: dict[str, str]) -> tuple[int | None, Any, str]:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }
    status: int | None = None
    async with httpx.AsyncClient(
        timeout=_TIMEOUT,
        **egress.async_client_kwargs(egress.RENDER_API, "render"),
    ) as client:
        async with client.stream(
            "GET", _API_URL, params=params, headers=headers
        ) as response:
            status = response.status_code
            if status != 200:
                return status, None, "http_status"
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > _MAX_RESPONSE_BYTES:
                    return status, None, "response_too_large"
    try:
        return status, json.loads(bytes(body)), ""
    except (ValueError, TypeError):
        return status, None, "invalid_json"


def _fmt(value: float | None, digits: int) -> str:
    return "unavailable" if value is None else f"{value:.{digits}f}"


def _log_result(result: dict[str, Any]) -> None:
    window = (
        f"{result.get('window_start') or _iso(_WINDOW_START)}.."
        f"{result.get('window_end') or _iso(_WINDOW_END)}"
    )
    if not result.get("ok"):
        logger.warning(
            "[BANDWIDTH_SOURCES] failed service=%s window=%s reason=%s http_status=%s",
            result.get("service_id") or "missing",
            window,
            result.get("reason") or "unknown",
            result.get("http_status") if result.get("http_status") is not None else "none",
        )
        return

    logger.info(
        "[BANDWIDTH_SOURCES] response http_status=%s series=%d expected_hours=%d",
        result.get("http_status"),
        result["series_count"],
        result["expected_hours"],
    )
    for name, series in result["sources"].items():
        bytes_total = (
            "unavailable" if series["bytes_total"] is None else series["bytes_total"]
        )
        logger.info(
            "[BANDWIDTH_SOURCES] source=%s unit=%s unit_assumed_bytes=%s points=%d "
            "missing_hours=%d outside_window_points=%d raw_total=%.6f "
            "bytes_total=%s mb=%s gb=%s",
            name,
            series["unit"],
            series["unit_assumed_bytes"],
            series["points"],
            series["missing_hours"],
            series["outside_window_points"],
            series["raw_total"],
            bytes_total,
            _fmt(series["mb_total"], 6),
            _fmt(series["gb_total"], 9),
        )
        hourly = series["hourly"]
        # A month-to-date window can hold ~720 hourly points; keep the log
        # bounded to the most recent 24.  The fixed forensic week keeps its
        # full detail because it is already small.
        if int(result.get("expected_hours") or 0) > 24 * 7:
            hourly = hourly[-24:]
        for start in range(0, len(hourly), _HOURLY_LOG_CHUNK):
            chunk = hourly[start:start + _HOURLY_LOG_CHUNK]
            rendered = " ".join(
                f"{_iso(observed_at)}={amount:g}" for observed_at, amount in chunk
            )
            logger.info(
                "[BANDWIDTH_SOURCES] source=%s hourly %d-%d %s",
                name,
                start + 1,
                start + len(chunk),
                rendered,
            )

    logger.info(
        "[BANDWIDTH_SOURCES] completeness expected_hours=%d series=%d "
        "hours_with_any_data=%d missing_hours=%d total_present=%s "
        "parts_present=%s parts_sum_raw=%s total_raw=%s parts_match_total=%s "
        "mixed_units=%s unexpected_sources=%s",
        result["expected_hours"],
        result["series_count"],
        result["hours_with_any_data"],
        result["missing_hours"],
        result["total_present"],
        ",".join(result["parts_present"]) or "none",
        _fmt(result["parts_sum_raw"], 6),
        _fmt(result["total_raw"], 6),
        result["parts_match_total"],
        result["mixed_units"],
        ",".join(result["unexpected_sources"]) or "none",
    )


def _window_for(now: datetime) -> tuple[datetime, datetime, int]:
    """Current UTC month-to-date, bounded to Render's 30-day lookback."""
    current = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    end = current.astimezone(timezone.utc).replace(
        minute=0, second=0, microsecond=0
    )
    start = end.replace(day=1, hour=0)
    if end - start > timedelta(days=30):
        start = end - timedelta(days=30)
    return start, end, max(1, int((end - start).total_seconds() // 3600))


async def run_if_enabled(
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run at most one bounded read-only request, only when explicitly enabled.

    Without ``now`` the fixed forensic window is used (tests and the original
    investigation).  The lifecycle passes ``now`` and measures the current UTC
    month.
    """
    if not is_enabled():
        return {"ran": False, "ok": False, "reason": "disabled"}

    if now is None:
        window_start, window_end, expected_hours = (
            _WINDOW_START, _WINDOW_END, _EXPECTED_HOURS
        )
    else:
        window_start, window_end, expected_hours = _window_for(now)

    api_key = os.getenv("RENDER_API_KEY", "").strip()
    service_id = os.getenv("RENDER_SERVICE_ID", "").strip()
    if not api_key:
        result = _failed("missing_api_key", service_id=service_id)
        _log_result(result)
        _record_snapshot(result)
        return result
    if not service_id:
        result = _failed("missing_service_id")
        _log_result(result)
        _record_snapshot(result)
        return result

    params = {
        "resource": service_id,
        "startTime": _iso(window_start),
        "endTime": _iso(window_end),
    }
    logger.info(
        "[BANDWIDTH_SOURCES] start service=%s window=%s..%s endpoint=%s",
        service_id,
        _iso(window_start),
        _iso(window_end),
        _API_URL,
    )

    try:
        status, payload, reason = await _fetch(api_key, params)
    except asyncio.CancelledError:
        raise
    except httpx.TimeoutException:
        result = _failed("timeout", service_id=service_id)
    except httpx.RequestError as exc:
        result = _failed(
            f"request_failed:{type(exc).__name__}", service_id=service_id
        )
    except Exception as exc:  # noqa: BLE001 - external payloads are untrusted
        result = _failed(
            f"request_failed:{type(exc).__name__}", service_id=service_id
        )
    else:
        if reason:
            result = _failed(reason, service_id=service_id, http_status=status)
        else:
            result = _parse_payload(
                payload,
                service_id=service_id,
                window_start=window_start,
                window_end=window_end,
                expected_hours=expected_hours,
            )
            result["http_status"] = status
    _log_result(result)
    _record_snapshot(result)
    return result


async def maybe_run_if_enabled(now: datetime | None = None) -> dict[str, Any]:
    """Run at most once per six hours from the existing heartbeat."""
    global _last_run
    if not is_enabled():
        return {"ran": False, "ok": False, "reason": "disabled"}
    from backend.services import optional_traffic_service

    if not optional_traffic_service.is_enabled("render_sources_diagnostic"):
        return {"ran": False, "ok": False, "reason": "optional_traffic_off"}
    if time.monotonic() - _last_run < _RUN_INTERVAL_SECONDS:
        return {"ran": False, "ok": False, "reason": "not_due"}
    _last_run = time.monotonic()
    return await run_if_enabled(now=now or datetime.now(timezone.utc))


# ── bounded last-result snapshot (read-only panel) ──────────────────────────
#
# The Bandwidth panel may show the traffic-source split without issuing its own
# request. This keeps only the fixed counters, timestamps and per-source totals
# of the most recent run: no raw payload, no API key, no URL and no hourly
# series (a month-to-date window can hold ~720 points).

_last_snapshot: dict[str, Any] | None = None


def last_snapshot() -> dict[str, Any] | None:
    """The most recent run's bounded summary, or ``None`` if it never ran."""
    snapshot = _last_snapshot
    return dict(snapshot) if isinstance(snapshot, dict) else None


def _record_snapshot(result: dict[str, Any]) -> None:
    global _last_snapshot
    try:
        sources: dict[str, Any] = {}
        raw = result.get("sources")
        if isinstance(raw, dict):
            for name, series in raw.items():
                if not isinstance(series, dict):
                    continue
                sources[str(name)] = {
                    "bytes_total": series.get("bytes_total"),
                    "points": series.get("points"),
                    "missing_hours": series.get("missing_hours"),
                    "gb_total": series.get("gb_total"),
                }
        _last_snapshot = {
            "ran": bool(result.get("ran")),
            "ok": bool(result.get("ok")),
            "reason": str(result.get("reason") or ""),
            "http_status": result.get("http_status"),
            "window_start": result.get("window_start"),
            "window_end": result.get("window_end"),
            "expected_hours": result.get("expected_hours"),
            "hours_with_any_data": result.get("hours_with_any_data"),
            "missing_hours": result.get("missing_hours"),
            "total_present": result.get("total_present"),
            "parts_present": list(result.get("parts_present") or []),
            "parts_match_total": result.get("parts_match_total"),
            "sources": sources,
        }
    except Exception:  # noqa: BLE001 — never let a snapshot change a diagnostic
        _last_snapshot = None
