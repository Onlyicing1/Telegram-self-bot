"""Automatic and manual Model Maintenance (provider update, refresh, testing).

Durable ``bot_settings`` JSON documents own the maintenance state:
``ai_model_maintenance:v1`` holds the frequently changing schedules, results,
provider blocks and cooldown waits, while ``ai_model_maintenance_catalogs:v1``
holds the large provider catalogs and last-known-good copies. Legacy combined
documents are still readable and are migrated without losing catalogs. No
schema change, no second scheduler and no second model tester. Execution is
driven by the existing durable ``TaskScheduler`` wake loop: it asks this
service for due work, launches ONE tracked background execution, and this
service keeps hard single-flight claims so a manual click, a scheduled run and
a combined workflow can never overlap.

Design constraints:

* Provider failure is isolated per provider; a wrong key or a temporary outage
  never removes another provider's catalog or any user configuration.
* Discovery failure preserves the provider's last-known-good catalog. Only a
  successful, complete catalog response changes the current catalog.
* Newly available models are visible in the change report and are tested; only
  a complete test run proves eligibility and updates the shared ProviderManager
  candidate pool (the existing production pool, no restart needed).
* Rate limits, Retry-After, exhausted quota, authentication failures, removed
  models and temporary errors stay distinct. Cooldowns and Retry-After are
  respected; a user-disabled provider is never enabled.
* Schedules support every N minutes, every N hours, daily at HH:MM and weekly
  on selected weekdays at HH:MM using the existing scheduling primitives and
  IANA timezone convention (default ``TZ``). Missed occurrences during
  downtime are skipped forward, never replayed in a catch-up loop.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import os
from datetime import datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from backend.ai.scheduling import (
    DailySchedule,
    IntervalSchedule,
    WeeklySchedule,
    advance_interval,
    next_occurrence,
)
from backend.db import client as db_client

logger = logging.getLogger(__name__)

DOCUMENT_KEY = "ai_model_maintenance:v1"
CATALOGS_DOCUMENT_KEY = "ai_model_maintenance_catalogs:v1"
SCHEMA_VERSION = 1

JOB_IDS = ("provider_update", "model_refresh", "model_testing", "combined")
JOB_LABELS = {
    "provider_update": "Automatic Provider Update",
    "model_refresh": "Automatic Model Refresh",
    "model_testing": "Automatic Model Testing",
    "combined": "Combined Workflow",
}
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

#: A due occurrence older than this is skipped forward (downtime safety).
MAX_CATCHUP_SECONDS = 60.0
#: Bounded provider concurrency for discovery/refresh calls.
_REFRESH_CONCURRENCY = 3
#: Hard bounds on persisted state.
MAX_PROVIDERS = 32
MAX_MODELS_PER_PROVIDER = 1000
MAX_EVER_SEEN = 1200
MAX_CHANGE_LIST = 50
MAX_WAIT_MODELS = 500
MAX_REPORT_PROVIDERS = 30
#: Bounded historical cooldown snapshots inside ``last_result``. The full
#: canonical cooldown state lives in ``model_waits`` and ``waiting_snapshot()``;
#: storing the whole list in every result (and again in combined steps and
#: ``last_recovery``) repeated tens of kilobytes on each runtime write.
MAX_STORED_WAITING = 10

_DEFAULT_SCHEDULES: dict[str, dict[str, Any]] = {
    "provider_update": {"kind": "daily", "hour": 3, "minute": 0},
    "model_refresh": {"kind": "hours", "every": 6},
    "model_testing": {"kind": "hours", "every": 6},
    "combined": {"kind": "daily", "hour": 4, "minute": 30},
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _valid_tz(name: Any) -> str:
    text = str(name or "").strip()
    if not text:
        return ""
    if text == "UTC":
        return "UTC"
    try:
        ZoneInfo(text)
        return text
    except (ZoneInfoNotFoundError, ValueError):
        return ""


def default_timezone() -> str:
    return _valid_tz(os.getenv("TZ", "")) or _valid_tz("Asia/Tehran") or "UTC"


def _strip_timestamps(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _strip_timestamps(item)
            for key, item in value.items()
            if key != "updated_at"
        }
    if isinstance(value, list):
        return [_strip_timestamps(item) for item in value]
    return value


def _normalize_int(value: Any, low: int, high: int) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if low <= number <= high:
        return number
    return None


def normalize_schedule(value: Any, tz_default: str | None = None) -> dict[str, Any]:
    """Validate one maintenance schedule into its canonical persisted shape."""
    if not isinstance(value, dict):
        raise ValueError("schedule is required")
    kind = str(value.get("kind") or "").strip().lower()
    timezone_name = _valid_tz(value.get("timezone")) or _valid_tz(tz_default) or default_timezone()
    if kind == "minutes":
        every = _normalize_int(value.get("every", value.get("n")), 1, 1440)
        if every is None:
            raise ValueError("minutes interval must be from 1 to 1440")
        return {"kind": "minutes", "every": every, "timezone": timezone_name}
    if kind == "hours":
        every = _normalize_int(value.get("every", value.get("n")), 1, 168)
        if every is None:
            raise ValueError("hours interval must be from 1 to 168")
        return {"kind": "hours", "every": every, "timezone": timezone_name}
    hour = _normalize_int(value.get("hour"), 0, 23)
    minute = _normalize_int(value.get("minute", 0), 0, 59)
    if kind == "daily":
        if hour is None or minute is None:
            raise ValueError("daily time must use hour 0-23 and minute 0-59")
        return {"kind": "daily", "hour": hour, "minute": minute, "timezone": timezone_name}
    if kind == "weekly":
        raw_days = value.get("weekdays")
        if not isinstance(raw_days, (list, tuple)):
            raise ValueError("weekly schedule requires selected weekdays")
        days: list[int] = []
        for raw in raw_days:
            day = _normalize_int(raw, 0, 6)
            if day is None:
                raise ValueError("weekday must be 0-6 (Mon-Sun)")
            if day not in days:
                days.append(day)
        if not days or hour is None or minute is None:
            raise ValueError("weekly schedule requires weekdays and a valid time")
        return {
            "kind": "weekly",
            "weekdays": sorted(days),
            "hour": hour,
            "minute": minute,
            "timezone": timezone_name,
        }
    raise ValueError("schedule mode must be minutes, hours, daily or weekly")


def _schedule_object(schedule: dict[str, Any]):
    kind = schedule["kind"]
    if kind == "minutes":
        return IntervalSchedule(timedelta(minutes=int(schedule["every"])))
    if kind == "hours":
        return IntervalSchedule(timedelta(hours=int(schedule["every"])))
    zone = schedule["timezone"]
    clock = time(int(schedule.get("hour", 0)), int(schedule.get("minute", 0)))
    if kind == "daily":
        return DailySchedule(clock, zone)
    return [WeeklySchedule(int(day), clock, zone) for day in schedule["weekdays"]]


def next_run_for_schedule(schedule: dict[str, Any], reference: datetime) -> datetime:
    obj = _schedule_object(schedule)
    ref = reference.astimezone(timezone.utc)
    if isinstance(obj, IntervalSchedule):
        return advance_interval(ref, obj.interval, ref)
    if isinstance(obj, DailySchedule):
        return next_occurrence(obj, ref)
    return min(next_occurrence(item, ref) for item in obj)


def _next_after(schedule: dict[str, Any], previous: datetime | None, reference: datetime) -> datetime:
    """Next boundary strictly after ``reference``.

    Interval schedules stay anchored to the scheduled boundary so a delayed
    wake cannot drift the cadence. Daily/weekly schedules use the local wall
    clock. With no previous boundary (fresh schedule) the first run is one
    interval/day/week ahead from the reference.
    """
    obj = _schedule_object(schedule)
    ref = reference.astimezone(timezone.utc)
    if isinstance(obj, IntervalSchedule):
        anchor = previous.astimezone(timezone.utc) if previous is not None else ref
        if previous is None:
            return anchor + obj.interval
        return advance_interval(anchor, obj.interval, ref)
    if isinstance(obj, DailySchedule):
        return next_occurrence(obj, ref)
    return min(next_occurrence(item, ref) for item in obj)


def format_schedule(schedule: dict[str, Any]) -> str:
    try:
        kind = schedule.get("kind")
        tz = schedule.get("timezone", "UTC")
        if kind == "minutes":
            n = int(schedule.get("every", 0))
            return f"Every {n} minute{'s' if n != 1 else ''} ({tz})"
        if kind == "hours":
            n = int(schedule.get("every", 0))
            return f"Every {n} hour{'s' if n != 1 else ''} ({tz})"
        clock = f"{int(schedule.get('hour', 0)):02d}:{int(schedule.get('minute', 0)):02d}"
        if kind == "daily":
            return f"Daily at {clock} ({tz})"
        if kind == "weekly":
            days = ", ".join(
                WEEKDAYS[int(day)] for day in schedule.get("weekdays", []) if 0 <= int(day) <= 6
            )
            return f"Weekly on {days} at {clock} ({tz})"
    except Exception:
        pass
    return "Not configured"


def format_time(value: Any, tz_name: str | None = None) -> str:
    dt = _parse_dt(value)
    if dt is None:
        return "—"
    zone_name = _valid_tz(tz_name) or "UTC"
    try:
        zone = ZoneInfo(zone_name)
    except (ZoneInfoNotFoundError, ValueError):
        zone_name, zone = "UTC", timezone.utc  # type: ignore[assignment]
    local = dt.astimezone(zone)
    return f"{local.strftime('%Y-%m-%d %H:%M')} ({zone_name})"


def _default_job(job: str, tz_name: str) -> dict[str, Any]:
    schedule = normalize_schedule({**_DEFAULT_SCHEDULES[job], "timezone": tz_name}, tz_name)
    return {
        "enabled": False,
        "schedule": schedule,
        "last_execution_at": None,
        "next_execution_at": None,
        "last_result": {},
    }


def default_state(tz_name: str | None = None) -> dict[str, Any]:
    zone = _valid_tz(tz_name) or default_timezone()
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": _iso(_now()),
        "jobs": {job: _default_job(job, zone) for job in JOB_IDS},
        "catalogs": {},
        "providers": {},
        "model_waits": {},
        "provider_blocks": {},
        "recovery_due_at": None,
        "last_recovery": {},
    }


def _bound_text(value: Any, limit: int = 160) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    if not text:
        return None
    return text[:limit]


def _bound_list(values: Any, limit: int = MAX_CHANGE_LIST, chars: int = 200) -> list[str]:
    out: list[str] = []
    if not isinstance(values, (list, tuple)):
        return out
    for raw in values:
        text = _bound_text(raw, chars)
        if text and text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


_REFRESH_CHANGE_FIELDS = ("added", "removed", "returned", "metadata_changed")


def _compact_refresh_entry(entry: dict[str, Any]) -> None:
    """Drop per-provider change arrays duplicated by the top-level lists."""
    for field in _REFRESH_CHANGE_FIELDS:
        entry.pop(field, None)


def _compact_skipped_entry(entry: dict[str, Any]) -> dict[str, Any]:
    """Return a compact skipped-provider copy without mutating shared dicts."""
    compact = dict(entry)
    compact.pop("display_name", None)
    if compact.get("ok") is False:
        compact.pop("ok", None)
    if compact.get("skipped") is True:
        compact.pop("skipped", None)
    for field in ("kind", "waiting", "until", "discovered"):
        if compact.get(field) in (None, False, 0, ""):
            compact.pop(field, None)
    return compact


def _compact_result_for_job(entry: dict[str, Any], job: str | None) -> None:
    """Compact persisted result lists for one known job without touching live data."""
    if job == "model_refresh":
        for field in ("providers", "partial_failures"):
            entries = entry.get(field)
            if isinstance(entries, list):
                for item in entries:
                    if isinstance(item, dict):
                        _compact_refresh_entry(item)
        skipped = entry.get("skipped_providers")
        if isinstance(skipped, list):
            entry["skipped_providers"] = [
                _compact_skipped_entry(item)
                for item in skipped
                if isinstance(item, dict)
            ]
    elif job == "model_testing":
        providers = entry.get("providers")
        if isinstance(providers, list):
            compacted = []
            for item in providers:
                if not isinstance(item, dict):
                    continue
                compact_item = {
                    key: item[key]
                    for key in ("provider", "status", "validated")
                    if key in item
                }
                if compact_item:
                    compacted.append(compact_item)
            entry["providers"] = compacted
        elif "providers" in entry:
            entry["providers"] = []
        skipped = entry.get("skipped_providers")
        if isinstance(skipped, list):
            entry["skipped_providers"] = [
                _compact_skipped_entry(item)
                for item in skipped
                if isinstance(item, dict)
            ]
        summary = entry.get("summary")
        if isinstance(summary, dict) and summary:
            reduced = {
                key: value
                for key, value in summary.items()
                if not (key in entry and entry[key] == value)
            }
            if reduced:
                entry["summary"] = reduced
            else:
                entry.pop("summary", None)
    elif job == "combined":
        steps = entry.get("steps")
        if isinstance(steps, dict):
            for name, step in steps.items():
                if isinstance(step, dict):
                    _compact_result_for_job(step, str(name))


def _compact_result_for_storage(
    result: Any, job: str | None = None
) -> dict[str, Any]:
    """Bound duplicated snapshots in a persisted job result.

    The returned result of a live run is unchanged. Only the copy stored in
    ``last_result`` / ``last_recovery`` keeps a bounded prefix of
    ``waiting_for_cooldown`` and records the full count separately, and
    historical provider-level change/skip arrays are removed or summarized.
    ``provider_update.providers`` stays intact for Provider Discovery. The full
    live cooldown list remains owned by ``model_waits`` and
    ``waiting_snapshot()``, so no cooldown or recovery decision depends on the
    stored historical snapshot.
    """
    if not isinstance(result, dict):
        return {}
    stored = copy.deepcopy(result)

    def _compact_entry(entry: dict[str, Any]) -> None:
        waiting = entry.get("waiting_for_cooldown")
        if isinstance(waiting, list) and len(waiting) > MAX_STORED_WAITING:
            entry["waiting_for_cooldown"] = waiting[:MAX_STORED_WAITING]
            entry["waiting_for_cooldown_count"] = len(waiting)
        auth = entry.get("auth_failures")
        if isinstance(auth, list) and len(auth) > MAX_REPORT_PROVIDERS:
            entry["auth_failures"] = auth[:MAX_REPORT_PROVIDERS]
            entry["auth_failures_count"] = len(auth)

    _compact_entry(stored)
    _compact_result_for_job(stored, job)
    steps = stored.get("steps")
    if isinstance(steps, dict):
        for name, step in steps.items():
            if isinstance(step, dict):
                _compact_entry(step)
                if job != "combined":
                    _compact_result_for_job(step, str(name))
    return stored


def _compact_recovery_for_storage(result: Any) -> dict[str, Any]:
    """Keep a small ``last_recovery`` summary, not a second full result copy.

    The canonical bounded result lives in the target job's ``last_result``.
    ``last_recovery`` keeps scalar diagnostics, nested counter dicts and one
    summary per step. Lists are reduced to counts so cooldown and failure
    reports are never persisted twice. Legacy result dicts normalize into the
    same summary shape.
    """
    if not isinstance(result, dict):
        return {}
    summary: dict[str, Any] = {}
    for key, value in result.items():
        if key == "steps":
            continue
        if isinstance(value, list):
            count_key = f"{key}_count"
            count = result.get(count_key)
            if not isinstance(count, int) or isinstance(count, bool):
                count = len(value)
            summary[count_key] = count
        elif isinstance(value, dict):
            summary[key] = copy.deepcopy(value)
        else:
            summary[key] = value
    steps = result.get("steps")
    if isinstance(steps, dict):
        summary["steps"] = {
            str(name): _compact_recovery_for_storage(step)
            for name, step in steps.items()
            if isinstance(step, dict)
        }
    return summary


def _normalize_job(raw: Any, job: str, tz_name: str) -> dict[str, Any]:
    base = _default_job(job, tz_name)
    if not isinstance(raw, dict):
        return base
    schedule = raw.get("schedule")
    try:
        base["schedule"] = normalize_schedule(schedule, tz_name)
    except ValueError:
        base["schedule"] = normalize_schedule({**_DEFAULT_SCHEDULES[job], "timezone": tz_name}, tz_name)
    base["enabled"] = bool(raw.get("enabled")) if isinstance(raw.get("enabled"), bool) else False
    last_at = _parse_dt(raw.get("last_execution_at"))
    base["last_execution_at"] = _iso(last_at) if last_at else None
    next_at = _parse_dt(raw.get("next_execution_at"))
    base["next_execution_at"] = _iso(next_at) if next_at else None
    if isinstance(raw.get("last_result"), dict):
        base["last_result"] = _compact_result_for_storage(raw["last_result"], job)
    if not base["enabled"]:
        base["next_execution_at"] = None
    return base


def _normalize_state(raw: Any, tz_name: str | None = None) -> dict[str, Any]:
    zone = _valid_tz(tz_name) or default_timezone()
    state = default_state(zone)
    if not isinstance(raw, dict) or raw.get("schema_version") != SCHEMA_VERSION:
        return state
    raw_jobs = raw.get("jobs") if isinstance(raw.get("jobs"), dict) else {}
    state["jobs"] = {
        job: _normalize_job(raw_jobs.get(job), job, zone) for job in JOB_IDS
    }
    for key in ("catalogs", "providers", "provider_blocks"):
        value = raw.get(key)
        state[key] = copy.deepcopy(value) if isinstance(value, dict) else {}
    raw_recovery = raw.get("last_recovery")
    state["last_recovery"] = (
        _compact_recovery_for_storage(raw_recovery)
        if isinstance(raw_recovery, dict)
        else {}
    )
    waits = {}
    raw_waits = raw.get("model_waits")
    if isinstance(raw_waits, dict):
        for provider, models in list(raw_waits.items())[:MAX_PROVIDERS]:
            if not isinstance(models, dict):
                continue
            cleaned = {}
            for model, info in list(models.items())[:MAX_WAIT_MODELS]:
                if isinstance(info, dict) and _parse_dt(info.get("until")):
                    cleaned[str(model)] = {
                        "until": _iso(_parse_dt(info.get("until"))),
                        "reason": _bound_text(info.get("reason"), 64) or "waiting",
                    }
            if cleaned:
                waits[str(provider)] = cleaned
    state["model_waits"] = waits
    recovery = _parse_dt(raw.get("recovery_due_at"))
    state["recovery_due_at"] = _iso(recovery) if recovery else None
    state["updated_at"] = _iso(_now())
    return state


def _credential_fingerprint(provider: str) -> str:
    try:
        from backend.ai.model_discovery import (
            get_api_key_for_provider,
            get_base_url_for_provider,
        )

        key = get_api_key_for_provider(provider)
        base = get_base_url_for_provider(provider)
        if not key:
            return ""
        return hashlib.sha256(f"{key}\u0000{base}".encode("utf-8")).hexdigest()[:32]
    except Exception:
        return ""


def _model_meta(model: Any) -> dict[str, Any]:
    caps = sorted(str(c)[:64] for c in (getattr(model, "capabilities", []) or [])[:20])
    return {
        "name": _bound_text(getattr(model, "name", "") or getattr(model, "id", ""), 200) or "",
        "context_length": int(getattr(model, "context_length", 0) or 0),
        "is_free": bool(getattr(model, "is_free", False)),
        "capabilities": caps,
    }


def _modelinfo_list(provider: str, catalog: dict[str, Any]) -> list[Any]:
    from backend.ai.model_discovery import ModelInfo

    lkg = catalog.get("last_known_good") if isinstance(catalog.get("last_known_good"), dict) else catalog
    models = lkg.get("models") if isinstance(lkg.get("models"), list) else []
    metadata = lkg.get("metadata") if isinstance(lkg.get("metadata"), dict) else {}
    out = []
    for raw_id in models[:MAX_MODELS_PER_PROVIDER]:
        model_id = str(raw_id or "").strip()
        if not model_id:
            continue
        meta = metadata.get(model_id) if isinstance(metadata.get(model_id), dict) else {}
        out.append(ModelInfo(
            id=model_id,
            name=str(meta.get("name") or model_id),
            provider=provider,
            context_length=int(meta.get("context_length") or 0),
            is_free=bool(meta.get("is_free", False)),
            capabilities=list(meta.get("capabilities") or []),
        ))
    return out


def _pm():
    try:
        from backend.ai.engine.engine import get_engine

        return get_engine().provider_manager
    except Exception:
        return None


def _disabled_by_user(pm: Any, provider: str) -> bool:
    if pm is None:
        return False
    try:
        if provider not in pm.list_providers():
            return False
        config = pm.get_provider_config(provider)
        return config is not None and not bool(getattr(config, "enabled", True))
    except Exception:
        return False


def _failure_wait_seconds(status: str, retry_after: float | None = None) -> float:
    if retry_after is not None:
        try:
            wait = float(retry_after)
            if wait > 0:
                return wait
        except (TypeError, ValueError):
            pass
    from backend.ai.providers.manager.health import FAILURE_PENALTIES

    if status == "TIMEOUT":
        return float(FAILURE_PENALTIES.get("timeout", 30.0))
    if status == "PROVIDER_ERROR":
        return float(FAILURE_PENALTIES.get("server", 60.0))
    if status == "BLOCKED":
        return float(FAILURE_PENALTIES.get("request", 60.0))
    return float(FAILURE_PENALTIES.get("unknown", 60.0))


class ModelMaintenanceService:
    """One persisted maintenance state with single-flight execution."""

    def __init__(self) -> None:
        self._state = default_state()
        self._loaded = False
        self._lock = asyncio.Lock()
        self._active = ""
        self._recovery_inflight = False
        self._last_persisted_signature: str | None = None
        self._last_persisted_catalog_signature: str | None = None
        self._catalog_load_failed = False

    # ── persistence / snapshot ──

    def reset_for_tests(self) -> None:
        self._state = default_state()
        self._loaded = False
        self._active = ""
        self._recovery_inflight = False
        self._last_persisted_signature = None
        self._last_persisted_catalog_signature = None
        self._catalog_load_failed = False

    def is_loaded(self) -> bool:
        return self._loaded

    def snapshot(self) -> dict[str, Any]:
        data = copy.deepcopy(self._state)
        data["running_job"] = self._active or ""
        return data

    def job(self, job: str) -> dict[str, Any] | None:
        if job not in JOB_IDS:
            return None
        return copy.deepcopy(self._state["jobs"][job])

    def waiting_snapshot(self) -> list[dict[str, Any]]:
        """Currently cooling models/providers (no side effects)."""
        return self._waiting_cooldown_entries(_now())

    async def load(self) -> dict[str, Any]:
        async with self._lock:
            try:
                raw, readable = await db_client.settings_document_state(DOCUMENT_KEY)
            except Exception as exc:  # noqa: BLE001 — read failure keeps defaults
                logger.warning("MODEL_MAINTENANCE load_failed error=%s", type(exc).__name__)
                raw, readable = None, False
            loaded_valid = False
            if readable and raw:
                try:
                    parsed = json.loads(raw)
                except (TypeError, ValueError):
                    parsed = None
                    logger.warning("MODEL_MAINTENANCE load_invalid_json")
                self._state = _normalize_state(parsed)
                loaded_valid = parsed is not None
            else:
                self._state = default_state()
            legacy_catalogs = self._state.get("catalogs")
            if not isinstance(legacy_catalogs, dict):
                legacy_catalogs = {}
            try:
                catalog_raw, catalog_readable = await db_client.settings_document_state(
                    CATALOGS_DOCUMENT_KEY
                )
            except Exception as exc:  # noqa: BLE001 — read failure keeps legacy data
                logger.warning(
                    "MODEL_MAINTENANCE catalog_load_failed error=%s", type(exc).__name__
                )
                catalog_raw, catalog_readable = None, False
            self._catalog_load_failed = not catalog_readable
            catalog_valid = False
            if catalog_readable and catalog_raw:
                try:
                    catalog_parsed = json.loads(catalog_raw)
                except (TypeError, ValueError):
                    catalog_parsed = None
                    logger.warning("MODEL_MAINTENANCE catalog_load_invalid_json")
                if isinstance(catalog_parsed, dict) and isinstance(
                    catalog_parsed.get("catalogs"), dict
                ):
                    self._state["catalogs"] = copy.deepcopy(catalog_parsed["catalogs"])
                    catalog_valid = True
            if not catalog_valid and not isinstance(self._state.get("catalogs"), dict):
                self._state["catalogs"] = {}
            self._loaded = True
            self._active = ""
            self._recovery_inflight = False
            self._last_persisted_signature = (
                self._state_signature() if loaded_valid else None
            )
            if catalog_valid:
                self._last_persisted_catalog_signature = self._catalog_signature()
            elif catalog_readable and catalog_raw:
                # A stored catalog document that could not be parsed is not
                # trusted as persisted; a later write replaces it.
                self._last_persisted_catalog_signature = None
            elif catalog_readable:
                # Missing split document: migrate only when legacy catalogs exist.
                self._last_persisted_catalog_signature = (
                    None if legacy_catalogs else self._catalog_signature()
                )
            else:
                self._last_persisted_catalog_signature = None
            summary = self._state
        logger.info(
            "MODEL_MAINTENANCE loaded readable=%s jobs_enabled=%d recovery_due=%s",
            bool(readable),
            sum(1 for job in summary["jobs"].values() if job.get("enabled")),
            bool(summary.get("recovery_due_at")),
        )
        return summary

    async def ensure_loaded(self) -> dict[str, Any]:
        if not self._loaded:
            await self.load()
        return self._state

    def _state_signature(self) -> str:
        document = copy.deepcopy(self._state)
        document.pop("catalogs", None)
        document.pop("updated_at", None)
        document["schema_version"] = SCHEMA_VERSION
        return json.dumps(document, separators=(",", ":"), sort_keys=True, default=str)

    def _catalog_signature(self) -> str:
        catalogs = self._state.get("catalogs")
        return json.dumps(
            _strip_timestamps(catalogs if isinstance(catalogs, dict) else {}),
            separators=(",", ":"),
            sort_keys=True,
            default=str,
        )

    def _document(self) -> str:
        self._state["updated_at"] = _iso(_now())
        document = copy.deepcopy(self._state)
        document.pop("catalogs", None)
        document["schema_version"] = SCHEMA_VERSION
        return json.dumps(document, separators=(",", ":"), sort_keys=True, default=str)

    def _catalog_document(self) -> str:
        catalogs = self._state.get("catalogs")
        document = {
            "schema_version": SCHEMA_VERSION,
            "updated_at": _iso(_now()),
            "catalogs": copy.deepcopy(catalogs if isinstance(catalogs, dict) else {}),
        }
        return json.dumps(document, separators=(",", ":"), sort_keys=True, default=str)

    async def _persist_locked(self) -> bool:
        signature = self._state_signature()
        catalog_signature = self._catalog_signature()
        runtime_dirty = signature != self._last_persisted_signature
        catalog_dirty = catalog_signature != self._last_persisted_catalog_signature
        if not runtime_dirty and not catalog_dirty:
            return True
        if catalog_dirty and self._catalog_load_failed:
            logger.warning("MODEL_MAINTENANCE catalog_load_unavailable")
            return False
        if catalog_dirty:
            # Catalog persistence must land before the runtime write drops the
            # legacy embedded copy, so a failure can never lose catalogs.
            catalog_payload = self._catalog_document()
            try:
                saved = await db_client.settings_document_write(
                    CATALOGS_DOCUMENT_KEY, catalog_payload
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "MODEL_MAINTENANCE catalog_write_failed error=%s", type(exc).__name__
                )
                return False
            if not saved:
                logger.warning("MODEL_MAINTENANCE catalog_write_refused")
                return False
            self._last_persisted_catalog_signature = catalog_signature
        if not runtime_dirty:
            return True
        payload = self._document()
        try:
            saved = await db_client.settings_document_write(DOCUMENT_KEY, payload)
        except Exception as exc:  # noqa: BLE001
            logger.warning("MODEL_MAINTENANCE write_failed error=%s", type(exc).__name__)
            return False
        if not saved:
            logger.warning("MODEL_MAINTENANCE write_refused")
            return False
        self._last_persisted_signature = signature
        return True

    # ── schedule configuration ──

    def _testing_auto_enabled(self) -> bool:
        return bool(
            self._state["jobs"]["combined"].get("enabled")
            or self._state["jobs"]["model_testing"].get("enabled")
        )

    def _configured_provider_names(self) -> set[str] | None:
        try:
            from backend.ai.discovery import scan_provider_configs

            return {
                p.name for p in scan_provider_configs()
                if getattr(p, "capability_kind", "chat") == "chat" and p.has_key
            }
        except Exception:
            return None

    def _recompute_recovery_due_locked(self, now: datetime) -> None:
        """Compute the earliest effective recovery deadline.

        Maintenance cooldown timestamps and ProviderManager's live
        cooldown/quarantine state describe the SAME provider/model pair. For
        one pair the later deadline wins, so a short Retry-After preserved in
        Maintenance can never wake Recovery before ProviderManager's longer
        model quarantine expires.
        """
        if not self._testing_auto_enabled():
            self._state["recovery_due_at"] = None
            return
        configured = self._configured_provider_names()
        auth_providers = {
            str(provider)
            for provider, block in self._state["provider_blocks"].items()
            if isinstance(block, dict) and block.get("kind") == "auth"
        }
        deadlines: dict[tuple[str, str], datetime] = {}

        def _configured(provider: str) -> bool:
            if configured is not None and provider not in configured:
                return False
            return provider not in auth_providers

        def _add(key: tuple[str, str], until: datetime | None) -> None:
            if until is None or until <= now:
                return
            current = deadlines.get(key)
            if current is None or until > current:
                deadlines[key] = until

        for provider, models in self._state["model_waits"].items():
            if not _configured(str(provider)):
                continue
            for model, info in (models or {}).items():
                _add((str(provider), str(model)), _parse_dt((info or {}).get("until")))
        for provider, block in self._state["provider_blocks"].items():
            if not isinstance(block, dict) or not _configured(str(provider)):
                continue
            _add((str(provider), "*"), _parse_dt(block.get("until")))

        pm = _pm()
        if pm is not None:
            try:
                provider_health = pm.health_snapshot()
            except Exception:
                provider_health = {}
            if isinstance(provider_health, dict):
                for provider, info in provider_health.items():
                    if not isinstance(info, dict) or not _configured(str(provider)):
                        continue
                    if info.get("state") not in ("cooling_down", "quarantined"):
                        continue
                    remaining = max(
                        float(info.get("cooldown_remaining_s") or 0.0),
                        float(info.get("quarantine_remaining_s") or 0.0),
                    )
                    if remaining > 0:
                        _add(
                            (str(provider), "*"),
                            now + timedelta(seconds=remaining),
                        )
            try:
                model_waits = pm.active_model_waits()
            except Exception:
                model_waits = {}
            if isinstance(model_waits, dict):
                for key, info in model_waits.items():
                    if not isinstance(key, tuple) or len(key) != 2 or not isinstance(info, dict):
                        continue
                    provider, model = str(key[0]), str(key[1])
                    if not provider or not model or not _configured(provider):
                        continue
                    remaining = max(
                        float(info.get("cooldown_remaining_s") or 0.0),
                        float(info.get("quarantine_remaining_s") or 0.0),
                    )
                    if remaining > 0:
                        _add((provider, model), now + timedelta(seconds=remaining))

        self._state["recovery_due_at"] = _iso(min(deadlines.values())) if deadlines else None

    async def update_job(
        self,
        job: str,
        *,
        enabled: Any = None,
        schedule: Any = None,
        timezone_name: Any = None,
    ) -> tuple[bool, str]:
        await self.ensure_loaded()
        if job not in JOB_IDS:
            return False, "Unknown maintenance job."
        async with self._lock:
            previous = copy.deepcopy(self._state["jobs"][job])
            current = self._state["jobs"][job]
            changed = False
            if enabled is not None:
                if not isinstance(enabled, bool):
                    return False, "Enabled must be on or off."
                if current.get("enabled") != enabled:
                    current["enabled"] = enabled
                    changed = True
            if schedule is not None:
                try:
                    normalized = normalize_schedule(
                        schedule, timezone_name or current["schedule"].get("timezone")
                    )
                except ValueError as exc:
                    self._state["jobs"][job] = previous
                    return False, str(exc)
                if normalized != current["schedule"]:
                    current["schedule"] = normalized
                    changed = True
            elif timezone_name is not None:
                zone = _valid_tz(timezone_name)
                if not zone:
                    return False, "Timezone must be a valid IANA name."
                normalized = normalize_schedule(
                    {**current["schedule"], "timezone": zone}, zone
                )
                if normalized != current["schedule"]:
                    current["schedule"] = normalized
                    changed = True
            if changed:
                now = _now()
                if current.get("enabled"):
                    base = _parse_dt(current.get("next_execution_at")) if schedule is None and timezone_name is None else None
                    if base is None or base <= now:
                        current["next_execution_at"] = _iso(
                            next_run_for_schedule(current["schedule"], now)
                        )
                else:
                    current["next_execution_at"] = None
                self._recompute_recovery_due_locked(now)
            if not changed:
                return True, "No change."
            ok = await self._persist_locked()
            if not ok:
                self._state["jobs"][job] = previous
                return False, "The settings store refused the write; nothing changed."
            return True, f"{JOB_LABELS[job]} updated."

    async def toggle_job(self, job: str) -> tuple[bool, str]:
        await self.ensure_loaded()
        if job not in JOB_IDS:
            return False, "Unknown maintenance job."
        enabled = not bool(self._state["jobs"][job].get("enabled"))
        return await self.update_job(job, enabled=enabled)

    async def set_mode(self, job: str, mode: str) -> tuple[bool, str]:
        await self.ensure_loaded()
        if job not in JOB_IDS:
            return False, "Unknown maintenance job."
        current = self._state["jobs"][job]["schedule"]
        tz = current.get("timezone") or default_timezone()
        if mode == "minutes":
            schedule = {"kind": "minutes", "every": 30, "timezone": tz}
        elif mode == "hours":
            schedule = {"kind": "hours", "every": 6, "timezone": tz}
        elif mode == "daily":
            schedule = {"kind": "daily", "hour": 3, "minute": 0, "timezone": tz}
        elif mode == "weekly":
            days = current.get("weekdays") if current.get("kind") == "weekly" else None
            if not days:
                days = [5, 1]
            schedule = {
                "kind": "weekly",
                "weekdays": list(days),
                "hour": int(current.get("hour", 4)) if current.get("kind") == "weekly" else 4,
                "minute": int(current.get("minute", 30)) if current.get("kind") == "weekly" else 30,
                "timezone": tz,
            }
        else:
            return False, "Unknown schedule mode."
        return await self.update_job(job, schedule=schedule)

    async def set_interval(self, job: str, kind: str, amount: Any) -> tuple[bool, str]:
        await self.ensure_loaded()
        if job not in JOB_IDS:
            return False, "Unknown maintenance job."
        if kind == "minutes":
            value = _normalize_int(amount, 1, 1440)
            if value is None:
                return False, "Minutes must be a whole number from 1 to 1440."
            schedule = {"kind": "minutes", "every": value}
        elif kind == "hours":
            value = _normalize_int(amount, 1, 168)
            if value is None:
                return False, "Hours must be a whole number from 1 to 168."
            schedule = {"kind": "hours", "every": value}
        else:
            return False, "Unknown interval unit."
        schedule["timezone"] = self._state["jobs"][job]["schedule"].get("timezone") or default_timezone()
        return await self.update_job(job, schedule=schedule)

    async def set_clock(self, job: str, kind: str, text: Any) -> tuple[bool, str]:
        await self.ensure_loaded()
        if job not in JOB_IDS:
            return False, "Unknown maintenance job."
        raw = str(text or "").strip().replace(":", " ")
        parts = raw.split()
        if len(parts) != 2:
            return False, "Enter a time like 03:00 or 04:30."
        hour = _normalize_int(parts[0], 0, 23)
        minute = _normalize_int(parts[1], 0, 59)
        if hour is None or minute is None:
            return False, "Enter a time like 03:00 or 04:30."
        current = self._state["jobs"][job]["schedule"]
        tz = current.get("timezone") or default_timezone()
        if kind == "daily":
            schedule = {"kind": "daily", "hour": hour, "minute": minute, "timezone": tz}
        elif kind == "weekly":
            days = current.get("weekdays") if current.get("kind") == "weekly" else [1, 5]
            schedule = {
                "kind": "weekly",
                "weekdays": list(days or [1, 5]),
                "hour": hour,
                "minute": minute,
                "timezone": tz,
            }
        else:
            return False, "Unknown clock mode."
        return await self.update_job(job, schedule=schedule)

    async def set_weekday(self, job: str, weekday: Any) -> tuple[bool, str]:
        await self.ensure_loaded()
        if job not in JOB_IDS:
            return False, "Unknown maintenance job."
        day = _normalize_int(weekday, 0, 6)
        if day is None:
            return False, "Weekday must be Mon-Sun."
        current = self._state["jobs"][job]["schedule"]
        tz = current.get("timezone") or default_timezone()
        if current.get("kind") == "weekly":
            days = list(current.get("weekdays") or [])
            hour = int(current.get("hour", 4))
            minute = int(current.get("minute", 30))
            if day in days:
                if len(days) == 1:
                    return False, "Keep at least one weekday selected."
                days.remove(day)
            else:
                days.append(day)
        else:
            # Choosing a weekday from another mode switches to weekly with
            # that chosen day selected (never silently toggles it back off).
            days = [day]
            hour = int(current.get("hour", 4))
            minute = int(current.get("minute", 30))
        schedule = {
            "kind": "weekly",
            "weekdays": sorted(set(days)),
            "hour": hour,
            "minute": minute,
            "timezone": tz,
        }
        return await self.update_job(job, schedule=schedule)

    async def set_timezone(self, job: str, name: Any) -> tuple[bool, str]:
        await self.ensure_loaded()
        if job not in JOB_IDS:
            return False, "Unknown maintenance job."
        zone = _valid_tz(name)
        if not zone:
            return False, "Timezone must be a valid IANA name like Asia/Tehran."
        return await self.update_job(job, timezone_name=zone)

    # ── single-flight claims ──

    def is_running(self, job: str | None = None) -> bool:
        if not self._active:
            return False
        return True if job is None else self._active == job

    def try_claim(self, job: str) -> bool:
        if self._active:
            return False
        self._active = job
        return True

    def release(self, job: str) -> None:
        if self._active == job:
            self._active = ""

    # ── provider gating ──

    def _gate_provider(
        self,
        name: str,
        now: datetime,
        *,
        automatic: bool,
        pm: Any,
    ) -> tuple[bool, dict[str, Any]]:
        if _disabled_by_user(pm, name):
            self._state["provider_blocks"].pop(name, None)
            self._clear_provider_waits_locked(name)
            return False, {
                "provider": name,
                "reason": "disabled_by_user",
                "kind": "permanent",
                "until": None,
            }
        blocks = self._state["provider_blocks"]
        block = blocks.get(name)
        credential_changed = False
        if isinstance(block, dict):
            kind = block.get("kind")
            if kind == "auth":
                stored_fp = str(block.get("credential") or "")
                current_fp = _credential_fingerprint(name)
                if stored_fp and current_fp and stored_fp != current_fp:
                    blocks.pop(name, None)
                    credential_changed = True
                elif automatic:
                    return False, {
                        "provider": name,
                        "reason": "auth_failed",
                        "kind": "permanent",
                        "until": None,
                    }
            else:
                until = _parse_dt(block.get("until"))
                if until and until > now:
                    return False, {
                        "provider": name,
                        "reason": _bound_text(block.get("reason"), 64) or "waiting_cooldown",
                        "kind": "waiting",
                        "until": _iso(until),
                    }
                blocks.pop(name, None)
        if pm is not None:
            try:
                registered = name in pm.list_providers()
            except Exception:
                registered = False
            if registered:
                try:
                    health = pm.provider_health_state(name)
                except Exception:
                    health = {}
                state_value = health.get("state")
                if state_value == "disabled":
                    # A changed credential re-opens automatic probing; the
                    # next validated discovery/test proves it and resets health.
                    if automatic and not credential_changed:
                        blocks[name] = {
                            "kind": "auth",
                            "until": None,
                            "credential": _credential_fingerprint(name),
                            "reason": "auth_failed",
                            "recorded_at": _iso(now),
                        }
                        self._clear_provider_waits_locked(name)
                        return False, {
                            "provider": name,
                            "reason": "auth_failed",
                            "kind": "permanent",
                            "until": None,
                        }
                elif not health.get("available", True):
                    remaining = max(
                        float(health.get("cooldown_remaining_s") or 0.0),
                        float(health.get("quarantine_remaining_s") or 0.0),
                    )
                    if remaining > 0:
                        until = now + timedelta(seconds=remaining)
                        return False, {
                            "provider": name,
                            "reason": _bound_text(
                                health.get("reason") or state_value or "waiting_cooldown", 64
                            ),
                            "kind": "waiting",
                            "until": _iso(until),
                        }
        return True, {}

    def _clear_provider_waits_locked(self, provider: str) -> None:
        self._state["model_waits"].pop(provider, None)

    def _record_provider_block(
        self, provider: str, kind: str, now: datetime, *, reason: str, until: datetime | None = None
    ) -> None:
        block: dict[str, Any] = {
            "kind": kind,
            "reason": _bound_text(reason, 64) or kind,
            "recorded_at": _iso(now),
        }
        if until is not None:
            block["until"] = _iso(until)
        if kind == "auth":
            block["credential"] = _credential_fingerprint(provider)
            self._clear_provider_waits_locked(provider)
        self._state["provider_blocks"][provider] = block

    def _waiting_cooldown_entries(self, now: datetime, extra: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for provider, models in self._state["model_waits"].items():
            for model, info in (models or {}).items():
                until = _parse_dt((info or {}).get("until"))
                if until and until > now:
                    key = (provider, model)
                    if key in seen:
                        continue
                    seen.add(key)
                    entries.append({
                        "provider": provider,
                        "model": model,
                        "until": _iso(until),
                        "reason": (info or {}).get("reason") or "waiting_cooldown",
                    })
        for provider, block in self._state["provider_blocks"].items():
            if not isinstance(block, dict) or block.get("kind") == "auth":
                continue
            until = _parse_dt(block.get("until"))
            if until and until > now:
                key = (provider, "*")
                if key in seen:
                    continue
                seen.add(key)
                entries.append({
                    "provider": provider,
                    "model": "*",
                    "until": _iso(until),
                    "reason": block.get("reason") or "waiting_cooldown",
                })
        for item in extra or []:
            if item.get("kind") != "waiting" or not item.get("until"):
                continue
            key = (str(item.get("provider")), str(item.get("model") or "*"))
            if key in seen:
                continue
            seen.add(key)
            entries.append({
                "provider": key[0],
                "model": key[1],
                "until": item["until"],
                "reason": item.get("reason") or "waiting_cooldown",
            })
        pm = _pm()
        if pm is not None:
            try:
                provider_health = pm.health_snapshot()
            except Exception:
                provider_health = {}
            if isinstance(provider_health, dict):
                for provider, info in provider_health.items():
                    if not isinstance(info, dict):
                        continue
                    if info.get("state") not in ("cooling_down", "quarantined"):
                        continue
                    remaining = max(
                        float(info.get("cooldown_remaining_s") or 0.0),
                        float(info.get("quarantine_remaining_s") or 0.0),
                    )
                    if remaining <= 0:
                        continue
                    key = (str(provider), "*")
                    if key in seen:
                        continue
                    seen.add(key)
                    entries.append({
                        "provider": key[0],
                        "model": key[1],
                        "until": _iso(now + timedelta(seconds=remaining)),
                        "reason": "quarantined" if info.get("state") == "quarantined" else "cooling_down",
                    })
            try:
                model_waits = pm.active_model_waits()
            except Exception:
                model_waits = {}
            if isinstance(model_waits, dict):
                for key_raw, info in model_waits.items():
                    if not isinstance(key_raw, tuple) or len(key_raw) != 2 or not isinstance(info, dict):
                        continue
                    provider, model = str(key_raw[0]), str(key_raw[1])
                    if not provider or not model:
                        continue
                    remaining = max(
                        float(info.get("cooldown_remaining_s") or 0.0),
                        float(info.get("quarantine_remaining_s") or 0.0),
                    )
                    if remaining <= 0:
                        continue
                    key = (provider, model)
                    if key in seen:
                        continue
                    seen.add(key)
                    entries.append({
                        "provider": provider,
                        "model": model,
                        "until": _iso(now + timedelta(seconds=remaining)),
                        "reason": "quarantined" if info.get("state") == "quarantined" else "cooling_down",
                    })
        entries.sort(key=lambda item: (item.get("provider", ""), item.get("model", "")))
        return entries[:MAX_WAIT_MODELS]

    # ── provider update ──

    async def _do_provider_update(
        self, *, only_providers: set[str] | None = None, manual: bool = False
    ) -> tuple[dict[str, Any], list[Any]]:
        from backend.ai.discovery import probe_provider, scan_provider_configs

        now = _now()
        pm = _pm()
        configs = [p for p in scan_provider_configs() if p.capability_kind == "chat"]
        if only_providers:
            configs = [p for p in configs if p.name in only_providers]
        entries: list[dict[str, Any]] = []
        statuses: dict[str, Any] = {}
        waiting: list[dict[str, Any]] = []
        probes: list[tuple[Any, Any]] = []
        blocked_before = set(self._state["provider_blocks"])
        for p in sorted(configs, key=lambda item: item.name):
            statuses[p.name] = p
            if not p.has_key:
                self._state["provider_blocks"].pop(p.name, None)
                self._clear_provider_waits_locked(p.name)
                entries.append({
                    "provider": p.name,
                    "display_name": p.display_name,
                    "status": "not_configured",
                    "validated": False,
                    "has_key": False,
                    "changed": False,
                    "recovered": False,
                    "waiting": False,
                })
                continue
            allowed, skip = self._gate_provider(p.name, now, automatic=not manual, pm=pm)
            if not allowed:
                recovery = skip.get("reason") == "auth_failed" or skip.get("reason") == "disabled_by_user"
                entry = {
                    "provider": p.name,
                    "display_name": p.display_name,
                    "status": "skipped",
                    "validated": False,
                    "has_key": True,
                    "changed": False,
                    "recovered": False,
                    "waiting": skip.get("kind") == "waiting",
                    "reason": skip.get("reason"),
                    "until": skip.get("until"),
                    "recovery_status": "blocked_permanent" if recovery else "waiting_cooldown",
                }
                if skip.get("kind") == "waiting":
                    waiting.append(skip)
                entries.append(entry)
                continue
            probes.append((p, probe_provider(p.name)))

        semaphore = asyncio.Semaphore(_REFRESH_CONCURRENCY)

        async def _run_probe(p, coro):
            async with semaphore:
                try:
                    return p, await coro
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 — isolate provider failure
                    logger.warning(
                        "MODEL_MAINTENANCE provider_probe_failed provider=%s error=%s",
                        p.name, type(exc).__name__,
                    )
                    return p, None

        results = await asyncio.gather(*[_run_probe(p, coro) for p, coro in probes])
        for p, probed in results:
            previous = self._state["providers"].get(p.name) or {}
            if probed is None:
                until = now + timedelta(seconds=60)
                self._record_provider_block(
                    p.name, "temporary", now, reason="probe_failed", until=until,
                )
                entry = {
                    "provider": p.name,
                    "display_name": p.display_name,
                    "status": "probe_failed",
                    "validated": False,
                    "has_key": True,
                    "changed": bool(previous.get("status")),
                    "recovered": False,
                    "waiting": True,
                    "until": _iso(until),
                    "recovery_status": "waiting_cooldown",
                    "reason": "probe_failed",
                }
                entries.append(entry)
                statuses[p.name] = p
                continue
            statuses[p.name] = probed
            was_invalid = previous.get("status") == "invalid"
            was_blocked = p.name in blocked_before
            changed = bool(previous) and (
                previous.get("status") != probed.status
                or bool(previous.get("validated")) != bool(probed.validated)
            )
            recovered = bool(
                probed.status == "available" and probed.validated
                and (was_invalid or was_blocked)
            )
            if probed.status == "invalid":
                self._record_provider_block(p.name, "auth", now, reason="auth_failed")
                self._clear_provider_waits_locked(p.name)
                if pm is not None and hasattr(pm, "record_maintenance_failure"):
                    try:
                        pm.record_maintenance_failure(p.name, "", "AUTH_ERROR")
                    except Exception:
                        pass
                recovery_status = "auth_failed"
            elif probed.status == "available" and probed.validated:
                self._state["provider_blocks"].pop(p.name, None)
                if pm is not None and hasattr(pm, "record_maintenance_success"):
                    try:
                        pm.record_maintenance_success(p.name, "")
                    except Exception:
                        pass
                recovery_status = "recovered" if recovered else "healthy"
            elif probed.status == "available":
                recovery_status = "temporary_failure"
            else:
                recovery_status = "not_configured"
            entry = {
                "provider": p.name,
                "display_name": p.display_name,
                "status": probed.status,
                "validated": bool(probed.validated),
                "has_key": bool(probed.has_key),
                "default_model": probed.default_model,
                "changed": changed,
                "recovered": recovered,
                "waiting": False,
                "recovery_status": recovery_status,
            }
            entries.append(entry)
            self._state["providers"][p.name] = {
                "status": probed.status,
                "validated": bool(probed.validated),
                "has_key": bool(probed.has_key),
                "checked_at": _iso(now),
                "changed": changed,
                "recovered": recovered,
                "recovery_status": recovery_status,
            }

        entries = entries[:MAX_REPORT_PROVIDERS]
        available = sum(1 for e in entries if e.get("status") == "available")
        unverified = sum(
            1 for e in entries if e.get("status") == "available" and not e.get("validated")
        )
        invalid = sum(1 for e in entries if e.get("status") == "invalid")
        skipped = sum(1 for e in entries if e.get("status") == "skipped")
        failed_entries = [
            e for e in entries
            if e.get("status") in ("invalid", "probe_failed")
        ]
        recovered_names = [e["provider"] for e in entries if e.get("recovered")]
        auth_failures = [
            e for e in entries
            if e.get("status") == "invalid" or e.get("reason") == "auth_failed"
        ]
        result = {
            "ok": True,
            "partial": bool(failed_entries or waiting),
            "summary": {
                "providers_checked": len(configs) - skipped,
                "configured": sum(1 for p in configs if p.has_key),
                "available": available,
                "unverified": unverified,
                "invalid": invalid,
                "skipped": skipped,
                "failed": len(failed_entries),
                "recovered": len(recovered_names),
            },
            "providers": entries,
            "waiting_for_cooldown": self._waiting_cooldown_entries(now, waiting),
            "auth_failures": auth_failures,
            "recovered": recovered_names,
            "partial_failures": failed_entries,
        }
        logger.info(
            "MODEL_MAINTENANCE provider_update checked=%d available=%d invalid=%d skipped=%d",
            result["summary"]["providers_checked"],
            available, invalid, skipped,
        )
        return result, [statuses[p.name] for p in sorted(configs, key=lambda item: item.name)]

    # ── model refresh ──

    async def _refresh_one_provider(
        self,
        status: Any,
        now: datetime,
        *,
        automatic: bool,
        pm: Any,
    ) -> tuple[dict[str, Any], Any | None, list[Any] | None]:
        from backend.ai import model_discovery

        name = status.name
        had_block_before = name in self._state["provider_blocks"]
        if not status.has_key:
            self._state["provider_blocks"].pop(name, None)
            self._clear_provider_waits_locked(name)
            return ({
                "provider": name,
                "display_name": status.display_name,
                "status": "not_configured",
                "ok": False,
                "skipped": True,
                "reason": "not_configured",
                "discovered": 0,
            }, None, None)
        allowed, skip = self._gate_provider(name, now, automatic=automatic, pm=pm)
        if not allowed:
            catalog = self._state["catalogs"].get(name) or {}
            same_catalog = _modelinfo_list(name, catalog) if catalog else None
            return ({
                "provider": name,
                "display_name": status.display_name,
                "status": "skipped",
                "ok": False,
                "skipped": True,
                "reason": skip.get("reason"),
                "kind": skip.get("kind"),
                "waiting": skip.get("kind") == "waiting",
                "until": skip.get("until"),
                "discovered": len(catalog.get("models") or []),
                "recovery_status": "blocked_permanent" if skip.get("reason") in ("auth_failed", "disabled_by_user") else "waiting_cooldown",
            }, status, same_catalog)

        api_key = model_discovery.get_api_key_for_provider(name)
        base_url = model_discovery.get_base_url_for_provider(name)
        if not api_key:
            return ({
                "provider": name,
                "display_name": status.display_name,
                "status": "not_configured",
                "ok": False,
                "skipped": True,
                "reason": "no_credentials",
                "discovered": 0,
            }, status, None)

        models: list[Any] = []
        fetch_exc = False
        try:
            models = await model_discovery.fetch_models(
                name, api_key, base_url, force_refresh=True
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — isolate provider failure
            fetch_exc = True
            logger.warning(
                "MODEL_MAINTENANCE refresh_failed provider=%s error=%s",
                name, type(exc).__name__,
            )
        fetch_status = model_discovery.get_last_fetch_status(name)
        err = model_discovery.get_last_fetch_error(name)
        if not fetch_status and isinstance(models, list):
            if fetch_exc:
                fetch_status = "error"
            else:
                fetch_status = "ok" if models else "empty"
        if fetch_status not in ("ok", "empty"):
            http_status = err.get("http_status")
            retry_after = err.get("retry_after")
            wait_default = 60.0
            if http_status in (401, 403):
                kind, reason = "auth", "auth_failed"
                self._record_provider_block(name, "auth", now, reason=reason)
                if pm is not None and hasattr(pm, "record_maintenance_failure"):
                    try:
                        pm.record_maintenance_failure(name, "", "AUTH_ERROR")
                    except Exception:
                        pass
            elif http_status == 402:
                kind, reason = "quota", "quota_exhausted"
                self._record_provider_block(
                    name, "quota", now, reason=reason,
                    until=now + timedelta(seconds=float(retry_after or 600.0)),
                )
                if pm is not None and hasattr(pm, "record_maintenance_failure"):
                    try:
                        pm.record_maintenance_failure(name, "", "INSUFFICIENT_CREDITS", retry_after)
                    except Exception:
                        pass
            elif http_status == 429:
                kind, reason = "rate_limited", "rate_limited"
                self._record_provider_block(
                    name, "rate_limited", now, reason=reason,
                    until=now + timedelta(seconds=float(retry_after or wait_default)),
                )
                if pm is not None and hasattr(pm, "record_maintenance_failure"):
                    try:
                        pm.record_maintenance_failure(name, "", "RATE_LIMITED", retry_after)
                    except Exception:
                        pass
            else:
                kind, reason = "temporary", "discovery_failed"
                self._record_provider_block(
                    name, "temporary", now, reason=reason,
                    until=now + timedelta(seconds=float(retry_after or wait_default)),
                )
            catalog = self._state["catalogs"].get(name) or {}
            lkg = _modelinfo_list(name, catalog) if catalog else []
            return ({
                "provider": name,
                "display_name": status.display_name,
                "status": fetch_status or "error",
                "ok": False,
                "error_class": kind,
                "reason": reason,
                "http_status": http_status,
                "retry_after": retry_after,
                "discovered": len(catalog.get("models") or []),
                "added": [],
                "removed": [],
                "returned": [],
                "metadata_changed": [],
                "preserved_last_known_good": bool(catalog.get("models")),
                "partial_failure": True,
                "recovery_status": (
                    "auth_failed" if kind == "auth"
                    else "quota_exhausted" if kind == "quota"
                    else "waiting_cooldown"
                ),
                "until": _iso(now + timedelta(seconds=float(retry_after or wait_default))),
            }, status, lkg)

        actual_models = list(models) if fetch_status == "ok" else []
        previous = self._state["catalogs"].get(name) or {}
        previous_ids = list(previous.get("models") or [])
        previous_meta = previous.get("metadata") if isinstance(previous.get("metadata"), dict) else {}
        ever_seen_raw = previous.get("ever_seen") if isinstance(previous.get("ever_seen"), list) else []
        ever_seen = set(str(item) for item in ever_seen_raw)

        ids: list[str] = []
        metadata: dict[str, dict[str, Any]] = {}
        for model in actual_models:
            model_id = str(getattr(model, "id", "") or "").strip()
            if not model_id or model_id in metadata:
                continue
            ids.append(model_id)
            metadata[model_id] = _model_meta(model)
            if len(ids) >= MAX_MODELS_PER_PROVIDER:
                break

        previous_set = set(previous_ids)
        current_set = set(ids)
        added = [mid for mid in ids if mid not in previous_set and mid not in ever_seen]
        removed = [mid for mid in previous_ids if mid not in current_set]
        returned = [mid for mid in ids if mid not in previous_set and mid in ever_seen]
        metadata_changed = [
            mid for mid in ids
            if mid in previous_set and previous_meta.get(mid) != metadata.get(mid)
        ]
        ever_seen_list = sorted(ever_seen | current_set)[:MAX_EVER_SEEN]
        catalog_entry = {
            "models": ids,
            "metadata": metadata,
            "ever_seen": ever_seen_list,
            "status": fetch_status,
            "updated_at": _iso(now),
            "last_known_good": {
                "models": list(ids),
                "metadata": copy.deepcopy(metadata),
                "updated_at": _iso(now),
            },
        }
        was_blocked = had_block_before
        self._state["catalogs"][name] = catalog_entry
        self._state["provider_blocks"].pop(name, None)
        if pm is not None and hasattr(pm, "record_maintenance_success"):
            try:
                pm.record_maintenance_success(name, "")
            except Exception:
                pass
        result = ({
            "provider": name,
            "display_name": status.display_name,
            "status": fetch_status,
            "ok": True,
            "discovered": len(ids),
            "added": _bound_list(added),
            "removed": _bound_list(removed),
            "returned": _bound_list(returned),
            "metadata_changed": _bound_list(metadata_changed),
            "preserved_last_known_good": False,
            "recovered": was_blocked,
            "recovery_status": "recovered" if was_blocked else "healthy",
        }, status, actual_models)
        return result

    async def _do_model_refresh(
        self,
        *,
        providers_status: list[Any] | None = None,
        only_providers: set[str] | None = None,
        manual: bool = False,
    ) -> tuple[dict[str, Any], dict[str, list[Any]]]:
        from backend.ai.discovery import scan_provider_configs

        now = _now()
        pm = _pm()
        configs = [
            p for p in (providers_status if providers_status is not None else scan_provider_configs())
            if getattr(p, "capability_kind", "chat") == "chat"
        ]
        if only_providers:
            configs = [p for p in configs if p.name in only_providers]
        configs = sorted(configs, key=lambda item: item.name)
        semaphore = asyncio.Semaphore(_REFRESH_CONCURRENCY)

        async def _worker(status):
            async with semaphore:
                try:
                    return await self._refresh_one_provider(
                        status, now, automatic=not manual, pm=pm
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 — isolate provider failure
                    logger.warning(
                        "MODEL_MAINTENANCE refresh_worker_failed provider=%s error=%s",
                        getattr(status, "name", "?"), type(exc).__name__,
                    )
                    return ({
                        "provider": getattr(status, "name", "?"),
                        "display_name": getattr(status, "display_name", ""),
                        "status": "error",
                        "ok": False,
                        "error_class": "temporary",
                        "reason": "refresh_worker_failed",
                        "partial_failure": True,
                        "discovered": 0,
                    }, status, None)

        outputs = await asyncio.gather(*[_worker(status) for status in configs])
        entries: list[dict[str, Any]] = []
        catalogs: dict[str, list[Any]] = {}
        extra_waiting: list[dict[str, Any]] = []
        for entry, status, models in outputs:
            entries.append(entry)
            if models is not None:
                catalogs[entry["provider"]] = models
            if entry.get("waiting"):
                extra_waiting.append({
                    "provider": entry["provider"],
                    "model": "*",
                    "kind": "waiting",
                    "until": entry.get("until"),
                    "reason": entry.get("reason") or "waiting_cooldown",
                })
            if entry.get("reason") in ("auth_failed", "disabled_by_user"):
                # Permanent blocks are not cooldown waits.
                entry["kind"] = "permanent"

        failed_entries = [
            e for e in entries
            if e.get("partial_failure") or e.get("status") in ("error", "incomplete")
        ]
        skipped_entries = [e for e in entries if e.get("skipped")]
        checks = len([e for e in entries if not e.get("skipped")])
        summary = {
            "providers_checked": checks,
            "providers_skipped": len(skipped_entries),
            "providers_failed": len(failed_entries),
            "discovered": sum(int(e.get("discovered") or 0) for e in entries if not e.get("skipped")),
            "added": sum(len(e.get("added") or []) for e in entries),
            "removed": sum(len(e.get("removed") or []) for e in entries),
            "returned": sum(len(e.get("returned") or []) for e in entries),
            "metadata_changed": sum(len(e.get("metadata_changed") or []) for e in entries),
        }
        result = {
            "ok": True,
            "partial": bool(failed_entries or skipped_entries),
            "summary": summary,
            "providers": entries[:MAX_REPORT_PROVIDERS],
            "added": _bound_list(
                [f"{e['provider']}:{m}" for e in entries for m in (e.get("added") or [])]
            ),
            "removed": _bound_list(
                [f"{e['provider']}:{m}" for e in entries for m in (e.get("removed") or [])]
            ),
            "returned": _bound_list(
                [f"{e['provider']}:{m}" for e in entries for m in (e.get("returned") or [])]
            ),
            "metadata_changed": _bound_list(
                [f"{e['provider']}:{m}" for e in entries for m in (e.get("metadata_changed") or [])]
            ),
            "waiting_for_cooldown": self._waiting_cooldown_entries(now, extra_waiting),
            "partial_failures": failed_entries,
            "skipped_providers": skipped_entries,
            "recovered": [e["provider"] for e in entries if e.get("recovered")],
        }
        logger.info(
            "MODEL_MAINTENANCE model_refresh checked=%d failed=%d skipped=%d added=%d removed=%d returned=%d changed=%d",
            summary["providers_checked"], summary["providers_failed"],
            summary["providers_skipped"], summary["added"], summary["removed"],
            summary["returned"], summary["metadata_changed"],
        )
        return result, catalogs

    # ── model testing ──

    def _active_skip_pairs(self, now: datetime) -> set[tuple[str, str]]:
        """Pairs that must not be tested yet.

        Combines Maintenance's persisted waits with ProviderManager's live
        per-model cooldown/quarantine state. A model quarantined by runtime
        routing or an earlier Maintenance failure is skipped until the
        ProviderManager deadline expires.
        """
        pairs: set[tuple[str, str]] = set()
        auth_providers = {
            str(provider)
            for provider, block in self._state["provider_blocks"].items()
            if isinstance(block, dict) and block.get("kind") == "auth"
        }
        for provider, models in self._state["model_waits"].items():
            if str(provider) in auth_providers:
                continue
            for model, info in (models or {}).items():
                until = _parse_dt((info or {}).get("until"))
                if until and until > now:
                    pairs.add((str(provider), str(model)))
        pm = _pm()
        if pm is not None:
            try:
                model_waits = pm.active_model_waits()
            except Exception:
                model_waits = {}
            if isinstance(model_waits, dict):
                for key, info in model_waits.items():
                    if not isinstance(key, tuple) or len(key) != 2 or not isinstance(info, dict):
                        continue
                    provider, model = str(key[0]), str(key[1])
                    if not provider or not model or provider in auth_providers:
                        continue
                    remaining = max(
                        float(info.get("cooldown_remaining_s") or 0.0),
                        float(info.get("quarantine_remaining_s") or 0.0),
                    )
                    if remaining > 0:
                        pairs.add((provider, model))
        return pairs

    def _purge_expired_model_waits_locked(self, now: datetime) -> None:
        for provider in list(self._state["model_waits"]):
            models = self._state["model_waits"].get(provider) or {}
            kept = {
                model: info for model, info in models.items()
                if (_parse_dt((info or {}).get("until")) or now) > now
            }
            if kept:
                self._state["model_waits"][provider] = kept
            else:
                self._state["model_waits"].pop(provider, None)

    def _apply_test_results(
        self,
        payload: dict[str, Any],
        now: datetime,
        *,
        skipped_reports: list[dict[str, Any]] | None = None,
        skipped_pairs: set[tuple[str, str]] | None = None,
        previous_wait_pairs: set[tuple[str, str]] | None = None,
    ) -> dict[str, Any]:
        results = list(payload.get("results") or [])
        existing_summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
        partial = bool(payload.get("partial"))
        pm = _pm()
        recovered: list[dict[str, str]] = []
        recovered_seen: set[tuple[str, str]] = set()
        failed_by_provider: dict[str, dict[str, Any]] = {}
        auth_failures: list[dict[str, str]] = []
        if previous_wait_pairs is None:
            previous_wait_pairs = {
                (str(p), str(m))
                for p, models in self._state["model_waits"].items()
                for m in (models or {})
            }
        before_blocks = set(self._state["provider_blocks"])

        passed = 0
        failed = 0
        skipped = 0 + len(skipped_pairs or set())
        not_configured = 0
        not_attempted = 0
        rate_limited = 0
        invalid = 0
        auth_error = 0
        insufficient_credits = 0

        for raw in results:
            if not isinstance(raw, dict):
                continue
            provider = str(raw.get("provider") or "").strip()
            model = str(raw.get("model") or "").strip()
            status = str(raw.get("status") or "UNKNOWN_ERROR").upper()
            if not provider:
                continue
            if status == "AVAILABLE":
                passed += 1
                if not partial:
                    if pm is not None and hasattr(pm, "record_maintenance_success"):
                        try:
                            pm.record_maintenance_success(provider, model)
                        except Exception:
                            pass
                    self._state["model_waits"].get(provider, {}).pop(model, None)
                    if not self._state["model_waits"].get(provider):
                        self._state["model_waits"].pop(provider, None)
                    self._state["provider_blocks"].pop(provider, None)
                    key = (provider, model)
                    if (key in previous_wait_pairs or provider in before_blocks) and key not in recovered_seen:
                        recovered_seen.add(key)
                        recovered.append({"provider": provider, "model": model})
                continue
            if status in ("NOT_CONFIGURED", "NOT_TESTED", "NOT_ATTEMPTED"):
                if status == "NOT_CONFIGURED":
                    not_configured += 1
                else:
                    not_attempted += 1
                skipped += 1
                continue
            failed += 1
            if status == "RATE_LIMITED":
                rate_limited += 1
            elif status == "INVALID_MODEL":
                invalid += 1
            elif status == "AUTH_ERROR":
                auth_error += 1
            elif status == "INSUFFICIENT_CREDITS":
                insufficient_credits += 1
            bucket = failed_by_provider.setdefault(provider, {"provider": provider, "failed": 0, "reasons": []})
            bucket["failed"] += 1
            if status not in bucket["reasons"]:
                bucket["reasons"].append(status)
            if partial:
                continue
            retry_after = raw.get("retry_after")
            if pm is not None and hasattr(pm, "record_maintenance_failure"):
                try:
                    pm.record_maintenance_failure(provider, model, status, retry_after)
                except Exception:
                    pass
            if status == "AUTH_ERROR":
                self._record_provider_block(provider, "auth", now, reason="auth_failed")
                auth_failures.append({"provider": provider, "model": model, "reason": "auth_failed"})
                continue
            if status == "INSUFFICIENT_CREDITS":
                wait = float(retry_after) if retry_after else 600.0
                self._record_provider_block(
                    provider, "quota", now, reason="quota_exhausted",
                    until=now + timedelta(seconds=max(1.0, wait)),
                )
                continue
            if status == "INVALID_MODEL":
                self._state["model_waits"].get(provider, {}).pop(model, None)
                if not self._state["model_waits"].get(provider):
                    self._state["model_waits"].pop(provider, None)
                continue
            wait = _failure_wait_seconds(status, retry_after)
            # ProviderManager may escalate repeated failures to a longer model
            # quarantine (or record a longer cooldown); persist the later
            # deadline so Maintenance/Recovery never retests early.
            if pm is not None and hasattr(pm, "model_health_state"):
                try:
                    model_health = pm.model_health_state(provider, model)
                    wait = max(
                        wait,
                        float(model_health.get("cooldown_remaining_s") or 0.0),
                        float(model_health.get("quarantine_remaining_s") or 0.0),
                    )
                except Exception:
                    pass
            waits = self._state["model_waits"].setdefault(provider, {})
            waits[model] = {
                "until": _iso(now + timedelta(seconds=max(1.0, wait))),
                "reason": status.lower(),
            }

        if not partial:
            for entry in skipped_reports or []:
                if entry.get("reason") == "disabled_by_user" or entry.get("reason") == "auth_failed":
                    self._clear_provider_waits_locked(str(entry.get("provider") or ""))
            # Clear waits for providers whose every catalog model disappeared is
            # handled by the next refresh; only tested pairs change here.

        total = len(results)
        tested = max(0, total - not_configured - not_attempted)
        waiting_entries = self._waiting_cooldown_entries(now)
        discovered = int(existing_summary.get("total") or total) + len(skipped_pairs or set())
        skipped_total = skipped + len(skipped_reports or []) if skipped_reports else skipped
        summary = {
            "discovered": discovered,
            "tested": tested,
            "passed": passed,
            "failed": failed,
            "skipped": skipped_total,
            "not_configured": not_configured,
            "not_attempted": not_attempted,
            "rate_limited": rate_limited,
            "invalid": invalid,
            "auth_error": auth_error,
            "insufficient_credits": insufficient_credits,
            "partial": partial,
            "providers_skipped": len(skipped_reports or []),
            "waiting_count": len(waiting_entries),
            "recovered_count": len(recovered),
            "recovery_status": (
                "partial" if partial else
                "waiting_cooldown" if waiting_entries else
                "healthy" if failed == 0 else
                "partial_failure" if passed else "failed"
            ),
        }
        return {
            **summary,
            "waiting_for_cooldown": waiting_entries,
            "partial_failures": list(failed_by_provider.values())[:MAX_REPORT_PROVIDERS],
            "auth_failures": auth_failures,
            "recovered": recovered[:MAX_REPORT_PROVIDERS],
            "skipped_providers": list(skipped_reports or [])[:MAX_REPORT_PROVIDERS],
            "pool_updated": bool(not partial and passed >= 0),
        }

    async def _store_test_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        payload = dict(payload)
        payload["cached"] = False
        if payload.get("partial"):
            payload["snapshot_saved"] = False
            payload["snapshot_skipped_partial"] = True
        else:
            snapshot: dict[str, Any] = {}
            try:
                from backend.ai import test_snapshot

                snapshot = test_snapshot.build_snapshot(payload)
                saved = await test_snapshot.save_snapshot(snapshot)
            except Exception as exc:  # noqa: BLE001 — persistence never breaks a run
                logger.warning("MODEL_MAINTENANCE snapshot_failed error=%s", type(exc).__name__)
                saved = False
            payload["snapshot_saved"] = bool(saved)
            payload["snapshot_last_completed_at"] = (
                snapshot.get("last_completed_at") if saved else None
            )
        try:
            from backend.bot.handlers import ai as ai_module

            ai_module._last_test_payload = payload
        except Exception:
            pass
        return payload

    async def _do_model_testing(
        self,
        *,
        providers_status: list[Any] | None = None,
        catalogs: dict[str, list[Any]] | None = None,
        only_providers: set[str] | None = None,
        manual: bool = False,
        source: str = "maintenance",
        skip_if_no_eligible: bool = False,
    ) -> dict[str, Any]:
        from backend.ai import model_tester
        from backend.ai.discovery import scan_provider_configs

        now = _now()
        pm = _pm()
        previous_wait_pairs = {
            (str(provider), str(model))
            for provider, models in self._state["model_waits"].items()
            for model in (models or {})
        }
        self._purge_expired_model_waits_locked(now)
        # Automatic Model Testing reuses the last refreshed catalog instead of
        # asking every provider for its model list again; providers without a
        # refreshed catalog still use the tester's normal discovery path.
        if catalogs is None and self._state["catalogs"]:
            catalogs = {
                name: _modelinfo_list(name, catalog)
                for name, catalog in self._state["catalogs"].items()
                if isinstance(catalog, dict) and catalog.get("models")
            }
        # Always keep the full configured chat-provider list so skipped or
        # out-of-scope providers are PRESERVED in the candidate feed instead of
        # being cleared by a partial recovery run.
        base_statuses = [p for p in scan_provider_configs() if p.capability_kind == "chat"]
        if providers_status is not None:
            by_name = {
                p.name: p for p in providers_status
                if getattr(p, "capability_kind", "chat") == "chat"
            }
            statuses = [by_name.get(p.name, p) for p in base_statuses]
        else:
            statuses = base_statuses
        statuses = sorted(statuses, key=lambda item: item.name)
        for p in statuses:
            if not p.has_key:
                self._state["provider_blocks"].pop(p.name, None)
                self._clear_provider_waits_locked(p.name)
        configured = [p for p in statuses if p.has_key]
        if only_providers:
            scope = set(only_providers)
        else:
            scope = None

        allowed_names: set[str] = set()
        skipped_providers: set[str] = set()
        preserve: set[str] = set()
        skipped_reports: list[dict[str, Any]] = []
        for p in configured:
            if scope is not None and p.name not in scope:
                skipped_providers.add(p.name)
                preserve.add(p.name)
                continue
            allowed, skip = self._gate_provider(p.name, now, automatic=not manual, pm=pm)
            if not allowed:
                skipped_providers.add(p.name)
                preserve.add(p.name)
                skipped_reports.append({
                    **skip,
                    "model": "*",
                })
                continue
            allowed_names.add(p.name)

        skip_pairs = self._active_skip_pairs(now)
        payload_skip_pairs = set(skip_pairs)
        skipped_no_eligible = False
        if skip_if_no_eligible and allowed_names and catalogs is not None:
            catalog_ready = all(
                p.name in catalogs
                for p in configured
                if p.has_key and p.name not in skipped_providers
            )
            if catalog_ready:
                try:
                    targets, _discovered, _complete = await model_tester._build_targets(
                        [p for p in configured if p.name in allowed_names],
                        catalogs=catalogs,
                        skip_providers=skipped_providers,
                        skip_pairs=payload_skip_pairs,
                    )
                    skipped_no_eligible = not targets
                except Exception as exc:  # noqa: BLE001 — fall back to normal test path
                    logger.warning(
                        "MODEL_MAINTENANCE eligibility_check_failed error=%s",
                        type(exc).__name__,
                    )
        try:
            if not allowed_names:
                result_summary = self._apply_test_results(
                    {"success": True, "results": [], "summary": {}, "partial": False},
                    now,
                    skipped_reports=skipped_reports,
                    skipped_pairs=payload_skip_pairs,
                    previous_wait_pairs=previous_wait_pairs,
                )
                test_result = {"ok": True, **result_summary}
                test_result["snapshot_saved"] = False
            elif skipped_no_eligible:
                waiting_entries = self._waiting_cooldown_entries(now)
                skipped_count = len(payload_skip_pairs) + len(skipped_reports)
                recovery_status = "waiting_cooldown" if waiting_entries else "healthy"
                test_result = {
                    "ok": True,
                    "skipped_no_eligible": True,
                    "reason": "no_eligible_models",
                    "discovered": 0,
                    "tested": 0,
                    "passed": 0,
                    "failed": 0,
                    "skipped": skipped_count,
                    "not_configured": 0,
                    "not_attempted": 0,
                    "rate_limited": 0,
                    "invalid": 0,
                    "auth_error": 0,
                    "insufficient_credits": 0,
                    "partial": False,
                    "partial_failures": [],
                    "auth_failures": [],
                    "recovered": [],
                    "skipped_providers": skipped_reports,
                    "waiting_for_cooldown": waiting_entries,
                    "summary": {
                        "discovered": 0,
                        "tested": 0,
                        "passed": 0,
                        "failed": 0,
                        "skipped": skipped_count,
                        "not_configured": 0,
                        "not_attempted": 0,
                        "rate_limited": 0,
                        "invalid": 0,
                        "auth_error": 0,
                        "insufficient_credits": 0,
                        "partial": False,
                        "providers_skipped": len(skipped_reports),
                        "waiting_count": len(waiting_entries),
                        "recovered_count": 0,
                        "recovery_status": recovery_status,
                    },
                    "recovery_status": recovery_status,
                    "pool_updated": False,
                    "snapshot_saved": False,
                }
            else:
                payload = await model_tester.test_all_models(
                    owner_id=0,
                    providers_status=configured,
                    catalogs=catalogs,
                    skip_providers=skipped_providers,
                    skip_pairs=payload_skip_pairs,
                    preserve_providers=preserve,
                    per_provider_concurrency=1,
                    source=source,
                )
                payload = dict(payload)
                result_summary = self._apply_test_results(
                    payload,
                    now,
                    skipped_reports=skipped_reports,
                    skipped_pairs=payload_skip_pairs,
                    previous_wait_pairs=previous_wait_pairs,
                )
                stored = await self._store_test_payload(payload)
                payload = stored
                test_result = {"ok": True, **result_summary}
                test_result["providers"] = [
                    {
                        "provider": p.name,
                        "display_name": p.display_name,
                        "status": getattr(p, "status", ""),
                        "validated": bool(getattr(p, "validated", False)),
                    }
                    for p in configured[:MAX_REPORT_PROVIDERS]
                ]
                test_result["partial"] = bool(payload.get("partial"))
                test_result["snapshot_saved"] = bool(payload.get("snapshot_saved"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — isolate test job failure
            logger.warning("MODEL_MAINTENANCE test_failed error=%s", type(exc).__name__)
            test_result = {
                "ok": False,
                "error": type(exc).__name__,
                "summary": {},
                "discovered": 0,
                "tested": 0,
                "passed": 0,
                "failed": 0,
                "skipped": len(skipped_reports),
                "waiting_for_cooldown": self._waiting_cooldown_entries(now),
                "partial_failures": list(skipped_reports),
                "recovery_status": "failed",
            }
        test_result.setdefault("waiting_for_cooldown", self._waiting_cooldown_entries(now))
        if skipped_reports and not test_result.get("skipped_providers"):
            test_result["skipped_providers"] = skipped_reports
        if skipped_reports and test_result.get("ok"):
            # Include skipped provider waits in the visible partial status.
            test_result["partial"] = bool(test_result.get("partial") or any(
                item.get("kind") == "waiting" or item.get("reason") in ("auth_failed", "disabled_by_user")
                for item in skipped_reports
            ))
        logger.info(
            "MODEL_MAINTENANCE model_testing passed=%s failed=%s skipped=%s waiting=%s",
            test_result.get("passed"), test_result.get("failed"),
            test_result.get("skipped"), len(test_result.get("waiting_for_cooldown") or []),
        )
        return test_result

    # ── combined / recovery ──

    async def _do_combined(
        self,
        *,
        only_providers: set[str] | None = None,
        manual: bool = False,
        recovery: bool = False,
    ) -> dict[str, Any]:
        provider_result, statuses = await self._do_provider_update(
            only_providers=only_providers, manual=manual
        )
        refresh_result, catalogs = await self._do_model_refresh(
            providers_status=statuses,
            only_providers=only_providers,
            manual=manual,
        )
        # Providers that were refreshed successfully or preserved from LKG are
        # passed to the tester explicitly so it never re-fetches the catalog.
        test_statuses = [p for p in statuses if p.has_key]
        for p in test_statuses:
            if p.name not in catalogs:
                catalog = self._state["catalogs"].get(p.name) or {}
                catalogs[p.name] = _modelinfo_list(p.name, catalog) if catalog else []
        test_result = await self._do_model_testing(
            providers_status=test_statuses,
            catalogs=catalogs,
            only_providers=only_providers,
            manual=manual,
            source="maintenance",
            skip_if_no_eligible=recovery,
        )
        steps = {
            "provider_update": provider_result,
            "model_refresh": refresh_result,
            "model_testing": test_result,
        }
        ok = bool(test_result.get("ok"))
        return {
            "ok": ok,
            "partial": bool(
                provider_result.get("partial")
                or refresh_result.get("partial")
                or test_result.get("partial")
            ),
            "workflow": ["provider_update", "model_refresh", "model_testing", "pool_update"],
            "steps": steps,
            "testing_skipped": bool(test_result.get("skipped_no_eligible")),
            "recovery_status": test_result.get("recovery_status", "unknown"),
        }

    # ── public manual / scheduled execution ──

    async def _execute_job(
        self, job: str, *, manual: bool, only_providers: set[str] | None = None
    ) -> dict[str, Any]:
        if job == "provider_update":
            result, _statuses = await self._do_provider_update(
                only_providers=only_providers, manual=manual
            )
            return result
        if job == "model_refresh":
            result, _catalogs = await self._do_model_refresh(
                only_providers=only_providers, manual=manual
            )
            return result
        if job == "model_testing":
            return await self._do_model_testing(
                only_providers=only_providers, manual=manual, source="maintenance"
            )
        if job == "combined":
            return await self._do_combined(only_providers=only_providers, manual=manual)
        return {"ok": False, "error": "unknown_job"}

    async def _record_job_result(
        self,
        job: str,
        result: dict[str, Any],
        now: datetime,
        *,
        consumed: list[str] | None = None,
        recovery: bool = False,
        persist: bool = True,
    ) -> bool:
        async with self._lock:
            jobs = self._state["jobs"]
            jobs[job]["last_execution_at"] = _iso(now)
            jobs[job]["last_result"] = _compact_result_for_storage(result, job)
            if job == "combined" and consumed:
                steps = result.get("steps") if isinstance(result.get("steps"), dict) else {}
                for other in consumed:
                    if other not in jobs or other == "combined":
                        continue
                    step = steps.get(other) if isinstance(steps, dict) else None
                    if isinstance(step, dict):
                        stored = _compact_result_for_storage(step, other)
                        stored["via"] = "combined"
                    else:
                        stored = {"ok": bool(result.get("ok")), "via": "combined"}
                    jobs[other]["last_execution_at"] = _iso(now)
                    jobs[other]["last_result"] = stored
            if recovery:
                self._state["last_recovery"] = _compact_recovery_for_storage(result)
            self._recompute_recovery_due_locked(now)
            if persist:
                return await self._persist_locked()
        return True

    async def run_manual(self, job: str, *, preclaimed: bool = False) -> dict[str, Any]:
        await self.ensure_loaded()
        if job not in JOB_IDS:
            return {"ok": False, "error": "unknown_job"}
        if not preclaimed and not self.try_claim(job):
            return {"ok": False, "error": "already_running", "running": True}
        started = _now()
        result: dict[str, Any]
        try:
            result = await self._execute_job(job, manual=True)
        except asyncio.CancelledError:
            self._recovery_inflight = False
            self.release(job)
            raise
        except Exception as exc:  # noqa: BLE001 — never crash caller
            logger.warning("MODEL_MAINTENANCE manual_failed job=%s error=%s", job, type(exc).__name__)
            result = {"ok": False, "error": type(exc).__name__}
        finally:
            if self._active == job:
                self.release(job)
        result = dict(result)
        result["manual"] = True
        result["started_at"] = _iso(started)
        result["finished_at"] = _iso(_now())
        persisted = await self._record_job_result(job, result, _now())
        result["persisted"] = bool(persisted)
        return result

    def _due_recovery_providers(self, now: datetime) -> list[str]:
        providers: set[str] = set()
        for provider, models in self._state["model_waits"].items():
            if (self._state["provider_blocks"].get(provider) or {}).get("kind") == "auth":
                continue
            for info in (models or {}).values():
                until = _parse_dt((info or {}).get("until"))
                if until and until <= now:
                    providers.add(provider)
        configured = self._configured_provider_names()
        for provider, block in self._state["provider_blocks"].items():
            if configured is not None and provider not in configured:
                continue
            if not isinstance(block, dict) or block.get("kind") not in (
                "rate_limited", "quota", "temporary",
            ):
                continue
            until = _parse_dt(block.get("until"))
            if until and until <= now:
                providers.add(provider)
        pm = _pm()
        if pm is not None and hasattr(pm, "take_expired_waits"):
            try:
                expired_provider_waits, expired_model_waits = pm.take_expired_waits()
            except Exception:
                expired_provider_waits, expired_model_waits = set(), set()
            for provider in expired_provider_waits or set():
                name = str(provider)
                if configured is None or name in configured:
                    providers.add(name)
            for key in expired_model_waits or set():
                if not isinstance(key, tuple) or len(key) != 2:
                    continue
                name = str(key[0])
                if configured is None or name in configured:
                    providers.add(name)
        return sorted(providers)

    def next_due(self, reference: datetime | None = None) -> datetime | None:
        if not self._loaded or self._active:
            return None
        now = reference or _now()
        candidates: list[datetime] = []
        for job in JOB_IDS:
            state = self._state["jobs"][job]
            if not state.get("enabled"):
                continue
            dt = _parse_dt(state.get("next_execution_at"))
            if dt is not None:
                candidates.append(dt)
        if self._testing_auto_enabled() and not self._recovery_inflight:
            recovery = _parse_dt(self._state.get("recovery_due_at"))
            if recovery is not None:
                candidates.append(recovery)
        return min(candidates) if candidates else None

    async def take_due(self, reference: datetime | None = None) -> list[dict[str, Any]]:
        """Claim due work and advance its persisted boundary BEFORE it runs.

        Called by the existing TaskScheduler wake loop. A due occurrence that
        cannot claim the single-flight (a manual run is active) is deferred.
        An occurrence older than MAX_CATCHUP_SECONDS is skipped forward with
        no replay. Returns action descriptors for ``execute_actions``.
        """
        await self.ensure_loaded()
        now = reference or _now()
        async with self._lock:
            if self._active:
                return []
            jobs = self._state["jobs"]
            due_jobs: list[str] = []
            for job in JOB_IDS:
                state = jobs[job]
                if not state.get("enabled"):
                    continue
                scheduled = _parse_dt(state.get("next_execution_at"))
                if scheduled is None:
                    # Enabled but never anchored: anchor to the next boundary.
                    state["next_execution_at"] = _iso(
                        next_run_for_schedule(state["schedule"], now)
                    )
                    continue
                if scheduled <= now:
                    due_jobs.append(job)
            actions: list[dict[str, Any]] = []
            changed = False

            def _advance_and_skip(job: str, reason: str) -> None:
                nonlocal changed
                state = jobs[job]
                previous = _parse_dt(state.get("next_execution_at"))
                state["next_execution_at"] = _iso(
                    _next_after(state["schedule"], previous, now)
                )
                state["last_result"] = {
                    "ok": False,
                    "skipped": reason,
                    "at": _iso(now),
                }
                changed = True

            def _advance(job: str) -> None:
                nonlocal changed
                state = jobs[job]
                previous = _parse_dt(state.get("next_execution_at"))
                state["next_execution_at"] = _iso(
                    _next_after(state["schedule"], previous, now)
                )
                changed = True

            combined_due = "combined" in due_jobs
            combined_missed = False
            if combined_due:
                scheduled = _parse_dt(jobs["combined"].get("next_execution_at"))
                if scheduled and (now - scheduled).total_seconds() > MAX_CATCHUP_SECONDS:
                    combined_missed = True
                    _advance_and_skip("combined", "missed_during_downtime")

            if combined_due and not combined_missed:
                if not self.try_claim("combined"):
                    for job in due_jobs:
                        _advance_and_skip(job, "overlap_prevented")
                else:
                    consumed: list[str] = []
                    _advance("combined")
                    for job in due_jobs:
                        if job == "combined":
                            continue
                        scheduled = _parse_dt(jobs[job].get("next_execution_at"))
                        if scheduled and (now - scheduled).total_seconds() > MAX_CATCHUP_SECONDS:
                            _advance_and_skip(job, "missed_during_downtime")
                            continue
                        _advance(job)
                        consumed.append(job)
                    actions.append({
                        "kind": "combined",
                        "source": "scheduled",
                        "consumed": consumed,
                        "preclaimed": True,
                    })
                due_jobs = []
            elif combined_missed:
                due_jobs = [job for job in due_jobs if job != "combined"]

            if due_jobs:
                eligible_jobs: list[str] = []
                for job in due_jobs:
                    scheduled = _parse_dt(jobs[job].get("next_execution_at"))
                    if scheduled and (now - scheduled).total_seconds() > MAX_CATCHUP_SECONDS:
                        _advance_and_skip(job, "missed_during_downtime")
                        continue
                    eligible_jobs.append(job)
                if eligible_jobs:
                    first = eligible_jobs[0]
                    if self.try_claim(first):
                        _advance(first)
                        actions.append({
                            "kind": first,
                            "source": "scheduled",
                            "preclaimed": True,
                        })
                        for job in eligible_jobs[1:]:
                            # Sequential in the same execution task; claimed
                            # synchronously between actions when it starts.
                            _advance(job)
                            actions.append({
                                "kind": job,
                                "source": "scheduled",
                                "preclaimed": False,
                            })
                    else:
                        for job in eligible_jobs:
                            _advance_and_skip(job, "overlap_prevented")

            recovery = _parse_dt(self._state.get("recovery_due_at"))
            if (
                not actions
                and not self._active
                and self._testing_auto_enabled()
                and not self._recovery_inflight
                and recovery is not None
                and recovery <= now
            ):
                providers = self._due_recovery_providers(now)
                if providers:
                    if self.try_claim("recovery"):
                        self._recovery_inflight = True
                        self._state["recovery_due_at"] = None
                        changed = True
                        actions.append({
                            "kind": "recovery",
                            "source": "recovery",
                            "providers": providers,
                            "preclaimed": True,
                        })
                else:
                    self._recompute_recovery_due_locked(now)
                    changed = True

            if changed:
                await self._persist_locked()
            return actions

    async def execute_actions(self, actions: list[dict[str, Any]]) -> None:
        for action in actions:
            kind = str(action.get("kind") or "")
            if not kind:
                continue
            preclaimed = bool(action.get("preclaimed"))
            if not preclaimed:
                if not self.try_claim(kind):
                    continue
            started = _now()
            consumed = list(action.get("consumed") or [])
            result: dict[str, Any]
            try:
                if kind == "recovery":
                    providers = set(action.get("providers") or [])
                    result = await self._do_combined(
                        only_providers=providers, manual=False, recovery=True
                    )
                    result["source"] = "recovery"
                else:
                    result = await self._execute_job(kind, manual=False)
            except asyncio.CancelledError:
                result = {"ok": False, "error": "cancelled"}
                try:
                    if kind == "recovery":
                        self._recovery_inflight = False
                        async with self._lock:
                            self._recompute_recovery_due_locked(_now())
                            await self._persist_locked()
                    else:
                        await self._record_job_result(
                            kind, result, _now(), consumed=consumed, recovery=False,
                        )
                except Exception:
                    pass
                finally:
                    if kind == "recovery":
                        self._recovery_inflight = False
                    self.release(kind)
                raise
            except Exception as exc:  # noqa: BLE001 — isolate job failures
                logger.warning(
                    "MODEL_MAINTENANCE scheduled_failed job=%s error=%s",
                    kind, type(exc).__name__,
                )
                result = {"ok": False, "error": type(exc).__name__}
            finally:
                if kind == "recovery":
                    self._recovery_inflight = False
                if self._active == kind:
                    self.release(kind)

            result = dict(result)
            result["started_at"] = _iso(started)
            result["finished_at"] = _iso(_now())
            result["scheduled"] = action.get("source") == "scheduled"
            recovery = kind == "recovery"
            if recovery:
                target = "combined" if self._state["jobs"]["combined"].get("enabled") else "model_testing"
                if target == "model_testing" and isinstance(result.get("steps"), dict):
                    stored = dict(result["steps"].get("model_testing") or {})
                    stored.setdefault("ok", bool(result.get("ok")))
                    stored["recovery_status"] = result.get("recovery_status", "unknown")
                    stored["source"] = "recovery"
                    stored["via"] = "recovery"
                    await self._record_job_result(target, stored, _now(), recovery=True)
                else:
                    await self._record_job_result(target, result, _now(), recovery=True)
            else:
                await self._record_job_result(
                    kind, result, _now(), consumed=consumed, recovery=False
                )

    async def record_test_payload(
        self,
        payload: dict[str, Any],
        *,
        source: str = "panel",
        persist_artifacts: bool = False,
    ) -> dict[str, Any]:
        """Record a completed MANUAL Test Modules streaming run.

        The streaming handler already persisted the snapshot and its in-memory
        payload; this keeps maintenance's last result, cooldowns and recovery
        due in sync without doing a second database poll or snapshot write.
        """
        await self.ensure_loaded()
        now = _now()
        payload = dict(payload or {})
        summary = self._apply_test_results(payload, now)
        if persist_artifacts:
            await self._store_test_payload(payload)
        result = {
            "ok": bool(payload.get("success", True)),
            **summary,
            "source": source,
            "partial": bool(payload.get("partial")),
            "snapshot_saved": bool(payload.get("snapshot_saved")),
            "started_at": _iso(now),
            "finished_at": _iso(now),
            "manual": source == "panel",
        }
        await self._record_job_result("model_testing", result, now)
        return result


_service = ModelMaintenanceService()


def get_service() -> ModelMaintenanceService:
    return _service


def reset_for_tests() -> None:
    _service.reset_for_tests()


async def load() -> dict[str, Any]:
    return await _service.load()
