"""Emergency egress containment for large outbound transfers.

This module is an ADMISSION layer, not a second accounting or transfer-slot
system.

* Byte accounting, the persistent daily/monthly ledger and the independent 4 GB
  hard limit stay owned by :mod:`backend.services.outbound_bandwidth_service`.
  Every governed transfer still calls ``reserve_outbound_bytes`` exactly once,
  immediately before transmission. Admission never reserves, records or refunds
  ledger bytes, so a transfer is never counted twice.
* Concurrency stays owned by the governor's existing
  ``large_transfer_slot`` lease (one large transfer in flight, enforced at the
  upload boundary). Admission only PEEKS at that lease to refuse a large
  transfer before its download when the slot is already busy; it never takes a
  second slot and never changes the lease's bound.

What admission adds is the decision the ledger and the lease cannot make at the
start of an operation:

* a hard per-transfer size ceiling (configurable, tighter in emergency mode);
* a stricter daily payload cap evaluated against the SAME persisted daily
  ledger, including bytes admitted by transfers that have not reserved yet;
* a clear, deterministic refusal reason before a download starts.

Everything here is process-local and configuration-only. No new scheduler,
executor, Telegram client, database table, column or migration is introduced.
The mode is read from the process environment; Render does not hot-reload
environment variables into a running process, so changing it requires a
restart/redeploy.

Defaults are deliberately conservative and grounded in the existing policy:

* the existing ledger already allows 150,000,000 bytes/day and 4,000,000,000
  bytes/month, with an independent 4 GB hard stop;
* the existing lease allows one large transfer at a time, where "large" starts
  at 8 MiB;
* a Deep Save is limited to 50 MiB per file by default (DB-bounded 1-500 MiB);
* emergency mode therefore allows a 10 MiB transfer and 64 MiB of governed
  payload per UTC day - far below the existing ceilings, so it cannot raise or
  bypass them.
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)

MIB = 1024 * 1024

ENV_MODE = "EGRESS_EMERGENCY_MODE"
ENV_EMERGENCY_MAX_MB = "EGRESS_EMERGENCY_MAX_TRANSFER_MB"
ENV_EMERGENCY_DAILY_MB = "EGRESS_EMERGENCY_DAILY_MB"
ENV_MAX_MB = "EGRESS_TRANSFER_MAX_MB"
ENV_DAILY_MB = "EGRESS_TRANSFER_DAILY_MB"

#: Emergency-mode defaults (see the module docstring for the rationale).
DEFAULT_EMERGENCY_MAX_MB = 10
DEFAULT_EMERGENCY_DAILY_MB = 64

#: Normal-mode defaults: no additional size/daily cap beyond the existing
#: per-path limits, the governor ledger and the existing large-transfer lease.
DEFAULT_MAX_MB = 0
DEFAULT_DAILY_MB = 0

MAX_TRANSFER_MB_CEILING = 500
MAX_DAILY_MB_CEILING = 150

REFUSAL_INVALID_CONFIGURATION = "emergency_invalid_configuration"
REFUSAL_TRANSFER_TOO_LARGE = "emergency_transfer_too_large"
REFUSAL_CONCURRENT_TRANSFERS = "emergency_concurrent_transfers"
REFUSAL_DAILY_BUDGET = "emergency_daily_transfer_budget"
REFUSAL_MONTHLY_BUDGET = "emergency_monthly_egress_budget"
REFUSAL_ACCOUNTING_UNAVAILABLE = "emergency_accounting_unavailable"

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"", "0", "false", "no", "off"})


class EgressEmergencyDenied(Exception):
    """One admission decision refused a transfer, with a deterministic code.

    The exception is deliberately content-free: it carries a reason code, a
    bounded human-readable detail and the numbers used for the decision -
    never a chat id, file name, payload or credential.
    """

    def __init__(
        self,
        reason_code: str,
        detail: str,
        *,
        size_bytes: int = 0,
        limit_bytes: Optional[int] = None,
    ) -> None:
        self.reason_code = str(reason_code)
        self.detail = " ".join(str(detail or "").split())[:240]
        self.size_bytes = int(size_bytes)
        self.limit_bytes = None if limit_bytes is None else int(limit_bytes)
        super().__init__(f"{self.reason_code}: {self.detail}")

    @property
    def owner_message(self) -> str:
        """A bounded, owner-facing sentence; safe to place in a panel."""
        return f"egress containment refused it ({self.reason_code}): {self.detail}"


@dataclass(frozen=True)
class EmergencyConfig:
    enabled: bool
    valid: bool
    error: str
    max_transfer_bytes: Optional[int]
    daily_cap_bytes: Optional[int]
    emergency_max_transfer_bytes: int
    emergency_daily_cap_bytes: int


def _parse_bool(raw: Optional[str], name: str) -> tuple[bool, str]:
    if raw is None:
        return False, ""
    value = raw.strip().lower()
    if value in _TRUE_VALUES:
        return True, ""
    if value in _FALSE_VALUES:
        return False, ""
    return False, f"{name} must be one of 1/true/yes/on or 0/false/no/off"


def _parse_int(
    raw: Optional[str],
    name: str,
    default: int,
    minimum: int,
    maximum: int,
) -> tuple[int, str]:
    if raw is None or raw.strip() == "":
        return default, ""
    try:
        value = int(raw.strip())
    except (TypeError, ValueError):
        return default, f"{name} must be an integer"
    if value < minimum or value > maximum:
        return default, f"{name} must be between {minimum} and {maximum}"
    return value, ""


def load_config() -> EmergencyConfig:
    """Read the containment configuration from the process environment.

    A malformed value is never silently replaced by a default: ``valid`` is
    false and every governed admission is refused until the configuration is
    fixed. Reading a handful of variables per transfer is negligible and keeps
    tests (and a restarted process) honest.
    """
    errors: list[str] = []

    enabled, error = _parse_bool(os.getenv(ENV_MODE), ENV_MODE)
    if error:
        errors.append(error)

    emergency_max_mb, error = _parse_int(
        os.getenv(ENV_EMERGENCY_MAX_MB), ENV_EMERGENCY_MAX_MB,
        DEFAULT_EMERGENCY_MAX_MB, 1, MAX_TRANSFER_MB_CEILING,
    )
    if error:
        errors.append(error)

    emergency_daily_mb, error = _parse_int(
        os.getenv(ENV_EMERGENCY_DAILY_MB), ENV_EMERGENCY_DAILY_MB,
        DEFAULT_EMERGENCY_DAILY_MB, 1, MAX_DAILY_MB_CEILING,
    )
    if error:
        errors.append(error)

    max_mb, error = _parse_int(
        os.getenv(ENV_MAX_MB), ENV_MAX_MB, DEFAULT_MAX_MB,
        0, MAX_TRANSFER_MB_CEILING,
    )
    if error:
        errors.append(error)

    daily_mb, error = _parse_int(
        os.getenv(ENV_DAILY_MB), ENV_DAILY_MB, DEFAULT_DAILY_MB,
        0, MAX_DAILY_MB_CEILING,
    )
    if error:
        errors.append(error)

    valid = not errors
    emergency_max_bytes = emergency_max_mb * MIB

    # The effective ceiling is the tighter configured one; a disabled cap is
    # absent, never zero (zero would refuse every transfer).
    candidates = [
        value for value in (max_mb, emergency_max_mb if enabled else 0) if value > 0
    ]
    max_transfer_bytes = min(candidates) * MIB if candidates else None

    daily_candidates = [
        value for value in (daily_mb, emergency_daily_mb if enabled else 0) if value > 0
    ]
    daily_cap_bytes = min(daily_candidates) * MIB if daily_candidates else None

    return EmergencyConfig(
        enabled=enabled,
        valid=valid,
        error="; ".join(errors),
        max_transfer_bytes=max_transfer_bytes,
        daily_cap_bytes=daily_cap_bytes,
        emergency_max_transfer_bytes=emergency_max_bytes,
        emergency_daily_cap_bytes=emergency_daily_mb * MIB,
    )


# ── process-local admission bookkeeping ─────────────────────────────────────
#
# ``_inflight_bytes`` is admission bookkeeping only: bytes admitted by
# transfers that have not released yet. It is never persisted, never replaces
# the governor ledger, and is subtracted on release, so no byte is counted
# twice. It exists so two admissions that both pass preflight cannot together
# exceed a configured daily cap before either reserves.

_lock = threading.Lock()
_admitted = 0
_refused = 0
_refusals: Dict[str, int] = {}
_last_refusal = ""
_inflight_bytes = 0


def _reset_process_state() -> None:
    """Testing seam: clear counters (never called in production)."""
    global _admitted, _refused, _refusals, _last_refusal, _inflight_bytes
    with _lock:
        _admitted = 0
        _refused = 0
        _refusals = {}
        _last_refusal = ""
        _inflight_bytes = 0


def _record_refusal(reason: str) -> None:
    global _refused, _last_refusal
    with _lock:
        _refused += 1
        _refusals[reason] = _refusals.get(reason, 0) + 1
        _last_refusal = reason


def _deny(
    reason: str,
    detail: str,
    *,
    label: str,
    size_bytes: int = 0,
    limit_bytes: Optional[int] = None,
) -> EgressEmergencyDenied:
    _record_refusal(reason)
    logger.warning(
        "EGRESS_EMERGENCY_DENIED reason=%s label=%s bytes=%d limit=%s",
        reason, label, int(size_bytes),
        "none" if limit_bytes is None else int(limit_bytes),
    )
    return EgressEmergencyDenied(
        reason, detail, size_bytes=size_bytes, limit_bytes=limit_bytes,
    )


def _format_mib(value: int) -> str:
    return f"{int(value) / MIB:.1f} MiB"


def _default_usage_reader() -> Dict[str, Any]:
    from backend.services import outbound_bandwidth_service as governor

    return governor.get_outbound_usage_sync()


#: Indirection is the test seam; production always reads the real ledger.
_usage_reader: Callable[[], Dict[str, Any]] = _default_usage_reader


def _read_usage() -> Dict[str, Any]:
    try:
        usage = _usage_reader()
    except Exception as exc:  # noqa: BLE001 — unreadable accounting is explicit
        return {
            "available": False,
            "detail": f"accounting read failed ({type(exc).__name__})",
        }
    if not isinstance(usage, dict):
        return {"available": False, "detail": "accounting read returned no snapshot"}
    return usage


def _monthly_limit_bytes() -> int:
    from backend.services import outbound_bandwidth_service as governor

    return int(governor.MONTHLY_HARD_LIMIT_BYTES)


def _large_transfer_limits() -> tuple[int, int]:
    """The existing lease's ``(minimum_bytes, maximum_in_flight)``."""
    from backend.services import outbound_bandwidth_service as governor

    return (
        int(governor.LARGE_TRANSFER_MIN_BYTES),
        int(governor.MAX_CONCURRENT_LARGE_TRANSFERS),
    )


def _large_transfer_in_flight() -> int:
    """The existing lease's current holder count (peek only, no acquisition)."""
    try:
        from backend.services import outbound_bandwidth_service as governor

        return int(governor.large_transfers_in_flight())
    except Exception:  # noqa: BLE001 — a status read must never break a transfer
        return 0


def _try_acquire_lease(label: str, size: int) -> Optional[int]:
    """Acquire the EXISTING large-transfer lease, or refuse deterministically.

    Only used by paths that do not already hold the lease themselves; Save and
    rename acquire it at their upload boundary. The bound and its semantics are
    the governor's, never a second slot table.
    """
    from backend.services import outbound_bandwidth_service as governor

    try:
        return governor.acquire_large_transfer_slot(label, size)
    except governor.OutboundTransferBusyError as exc:
        raise _deny(
            REFUSAL_CONCURRENT_TRANSFERS,
            "a large outbound transfer is already in flight; retry when it finishes.",
            label=label,
            size_bytes=size,
            limit_bytes=governor.MAX_CONCURRENT_LARGE_TRANSFERS,
        ) from exc


def _release_lease(token: Optional[int]) -> None:
    if token is None:
        return
    try:
        from backend.services import outbound_bandwidth_service as governor

        governor.release_large_transfer_slot(token)
    except Exception:  # noqa: BLE001 — release must never mask the transfer result
        pass


class TransferAdmission:
    """One admitted transfer's admission record; release is idempotent."""

    __slots__ = ("_config", "_label", "_size_bytes", "_slot_token", "_released")

    def __init__(
        self,
        config: EmergencyConfig,
        label: str,
        size_bytes: int,
        slot_token: Optional[int] = None,
    ) -> None:
        self._config = config
        self._label = label
        self._size_bytes = max(0, int(size_bytes))
        self._slot_token = slot_token
        self._released = False

    @property
    def label(self) -> str:
        return self._label

    @property
    def max_transfer_bytes(self) -> Optional[int]:
        return self._config.max_transfer_bytes

    def ensure_size(self, byte_count: Any) -> None:
        """Refuse an actual size that exceeds the admitted ceiling.

        Used after a download whose declared size was unknown, so an oversized
        upload is still refused before it is transmitted.
        """
        global _inflight_bytes
        size = max(0, int(byte_count or 0))
        limit = self._config.max_transfer_bytes
        if limit is not None and size > limit:
            raise _deny(
                REFUSAL_TRANSFER_TOO_LARGE,
                f"{_format_mib(size)} exceeds the {_format_mib(limit)} transfer limit.",
                label=self._label,
                size_bytes=size,
                limit_bytes=limit,
            )
        if self._slot_token is None:
            large_min, _ = _large_transfer_limits()
            if size >= large_min:
                self._slot_token = _try_acquire_lease(self._label, size)
        with _lock:
            delta = size - self._size_bytes
            self._size_bytes = size
            if delta:
                _inflight_bytes = max(0, _inflight_bytes + delta)

    def release(self) -> None:
        global _inflight_bytes
        with _lock:
            if self._released:
                return
            self._released = True
            _inflight_bytes = max(0, _inflight_bytes - self._size_bytes)
            token = self._slot_token
            self._slot_token = None
        _release_lease(token)

    def __enter__(self) -> "TransferAdmission":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.release()
        return False

    async def __aenter__(self) -> "TransferAdmission":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        self.release()
        return False


def _admit(
    size_bytes: Any,
    label: str,
    usage: Dict[str, Any],
    *,
    hold_slot: bool = False,
) -> TransferAdmission:
    global _admitted, _inflight_bytes
    size = max(0, int(size_bytes or 0))
    config = load_config()

    if not config.valid:
        raise _deny(
            REFUSAL_INVALID_CONFIGURATION,
            f"the containment configuration is invalid ({config.error}).",
            label=label,
            size_bytes=size,
        )

    limit = config.max_transfer_bytes
    if limit is not None and size > limit:
        raise _deny(
            REFUSAL_TRANSFER_TOO_LARGE,
            f"{_format_mib(size)} exceeds the {_format_mib(limit)} transfer limit.",
            label=label,
            size_bytes=size,
            limit_bytes=limit,
        )

    available = usage.get("available") is True
    needs_usage = config.enabled or config.daily_cap_bytes is not None
    if not available and needs_usage:
        raise _deny(
            REFUSAL_ACCOUNTING_UNAVAILABLE,
            "reliable governed-usage accounting is unavailable.",
            label=label,
            size_bytes=size,
        )
    # Normal mode without a configured cap defers to the governor, whose
    # reservation still fails closed before the payload is transmitted.

    daily_used = max(0, int(usage.get("daily_used_bytes") or 0)) if available else 0
    monthly_used = max(0, int(usage.get("monthly_used_bytes") or 0)) if available else 0
    daily_cap = config.daily_cap_bytes
    monthly_limit = _monthly_limit_bytes() if available else 0
    large_min, large_max = _large_transfer_limits()
    in_flight = _large_transfer_in_flight()

    token: Optional[int] = None
    try:
        if hold_slot and size >= large_min:
            # This path does not acquire the lease itself, so admission holds
            # the EXISTING lease through the transfer.
            token = _try_acquire_lease(label, size)

        refusal: Optional[tuple[str, str, Optional[int]]] = None
        with _lock:
            inflight = _inflight_bytes
            if (size >= large_min and token is None
                    and in_flight >= large_max):
                # A pre-download courtesy check for paths whose upload boundary
                # re-checks authoritatively under `large_transfer_slot`.
                refusal = (
                    REFUSAL_CONCURRENT_TRANSFERS,
                    f"{in_flight} large transfer(s) are already in flight "
                    f"(limit {large_max}); this one was refused before its download.",
                    large_max,
                )
            elif (
                available
                and daily_cap is not None
                and daily_used + inflight + size > daily_cap
            ):
                refusal = (
                    REFUSAL_DAILY_BUDGET,
                    f"{_format_mib(daily_used + inflight + size)} would exceed the "
                    f"{_format_mib(daily_cap)} daily governed-transfer cap.",
                    daily_cap,
                )
            elif available and monthly_used + inflight + size >= monthly_limit:
                refusal = (
                    REFUSAL_MONTHLY_BUDGET,
                    "the monthly egress hard limit would be reached.",
                    monthly_limit,
                )
            else:
                _admitted += 1
                _inflight_bytes += size
                admission = TransferAdmission(config, label, size, token)
    except BaseException:
        _release_lease(token)
        raise

    if refusal is not None:
        _release_lease(token)
        reason, detail, refusal_limit = refusal
        raise _deny(
            reason, detail,
            label=label,
            size_bytes=size,
            limit_bytes=refusal_limit,
        )
    return admission


async def admit_transfer(
    size_bytes: Any, *, label: str, hold_slot: bool = False,
) -> TransferAdmission:
    """Admit one governed transfer, or raise :class:`EgressEmergencyDenied`.

    Only the local persisted ledger and the existing lease's in-flight count are
    read; no HTTP request and no Render API call is made. On success the caller
    owns the returned admission and MUST release it in a ``finally``.
    """
    usage = await asyncio.to_thread(_read_usage)
    return _admit(
        size_bytes, str(label or "transfer"), usage, hold_slot=bool(hold_slot),
    )


def admit_transfer_sync(
    size_bytes: Any, *, label: str, hold_slot: bool = False,
) -> TransferAdmission:
    """Synchronous admission for callers already running in a worker thread."""
    usage = _read_usage()
    return _admit(
        size_bytes, str(label or "transfer"), usage, hold_slot=bool(hold_slot),
    )


def check_transfer_size(byte_count: Any, *, label: str) -> None:
    """Enforce only the size ceiling, for an actual size learned after download."""
    config = load_config()
    if not config.valid:
        raise _deny(
            REFUSAL_INVALID_CONFIGURATION,
            f"the containment configuration is invalid ({config.error}).",
            label=str(label or "transfer"),
            size_bytes=max(0, int(byte_count or 0)),
        )
    limit = config.max_transfer_bytes
    size = max(0, int(byte_count or 0))
    if limit is not None and size > limit:
        raise _deny(
            REFUSAL_TRANSFER_TOO_LARGE,
            f"{_format_mib(size)} exceeds the {_format_mib(limit)} transfer limit.",
            label=str(label or "transfer"),
            size_bytes=size,
            limit_bytes=limit,
        )


def _process_snapshot() -> Dict[str, Any]:
    try:
        from backend.services import outbound_bandwidth_service as governor

        active = int(governor.large_transfers_in_flight())
        maximum = int(governor.MAX_CONCURRENT_LARGE_TRANSFERS)
    except Exception:  # noqa: BLE001 — status is read-only and never raises
        active = 0
        maximum = 1
    with _lock:
        return {
            "active": active,
            "max_concurrent": maximum,
            "inflight_bytes": _inflight_bytes,
            "admitted": _admitted,
            "refused": _refused,
            "refusals": dict(_refusals),
            "last_refusal": _last_refusal,
        }


def _status(
    config: EmergencyConfig,
    usage: Dict[str, Any],
    process: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if process is None:
        process = _process_snapshot()
    available = usage.get("available") is True
    daily_used = max(0, int(usage.get("daily_used_bytes") or 0)) if available else 0
    monthly_used = max(0, int(usage.get("monthly_used_bytes") or 0)) if available else 0
    daily_cap = config.daily_cap_bytes
    remaining = max(0, daily_cap - daily_used) if daily_cap is not None and available else None

    large_min, large_max = _large_transfer_limits()
    large_allowed = int(process.get("active") or 0) < int(
        process.get("max_concurrent") or large_max
    )

    allowed = True
    reason = ""
    if not config.valid:
        allowed = False
        reason = REFUSAL_INVALID_CONFIGURATION
    elif not available and (config.enabled or daily_cap is not None):
        allowed = False
        reason = REFUSAL_ACCOUNTING_UNAVAILABLE
    elif available and daily_cap is not None and daily_used >= daily_cap:
        allowed = False
        reason = REFUSAL_DAILY_BUDGET
    elif available and monthly_used >= _monthly_limit_bytes():
        allowed = False
        reason = REFUSAL_MONTHLY_BUDGET
    elif not large_allowed:
        # The existing lease is busy; a LARGE transfer would be refused. Small
        # transfers remain allowed, so this is reported, not a global block.
        reason = REFUSAL_CONCURRENT_TRANSFERS

    return {
        "enabled": config.enabled,
        "valid": config.valid,
        "error": config.error,
        "limits": {
            "max_transfer_bytes": config.max_transfer_bytes,
            "daily_cap_bytes": daily_cap,
            "large_transfer_min_bytes": large_min,
            "large_transfer_max": large_max,
        },
        "emergency_limits": {
            "max_transfer_bytes": config.emergency_max_transfer_bytes,
            "daily_cap_bytes": config.emergency_daily_cap_bytes,
        },
        "usage": {
            "available": available,
            "daily_used_bytes": daily_used,
            "monthly_used_bytes": monthly_used,
            "daily_remaining_bytes": remaining,
        },
        "process": process,
        "transfers_allowed": allowed,
        "large_transfers_allowed": large_allowed,
        "refusal_reason": reason,
    }


async def get_status(*, usage: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """A bounded, read-only status snapshot for the existing diagnostics panel."""
    if usage is None:
        usage = await asyncio.to_thread(_read_usage)
    return _status(load_config(), usage)


def get_status_sync(*, usage: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    if usage is None:
        usage = _read_usage()
    return _status(load_config(), usage)
