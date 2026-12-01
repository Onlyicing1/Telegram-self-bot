"""Emergency egress containment — admission, limits, refusal and status.

These tests exercise the REAL policy against explicit usage snapshots. The
containment layer never reserves bytes: the governor owns accounting, and
``test_admission_does_not_touch_the_reservation_ledger`` proves admission alone
records nothing.
"""
from __future__ import annotations

import asyncio

import pytest

from backend.services import egress_emergency as ec

MIB = 1024 * 1024

ENV_VARS = (
    ec.ENV_MODE,
    ec.ENV_EMERGENCY_MAX_MB,
    ec.ENV_EMERGENCY_DAILY_MB,
    ec.ENV_MAX_MB,
    ec.ENV_DAILY_MB,
)


@pytest.fixture(autouse=True)
def _clean_runtime(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    ec._reset_process_state()
    yield
    ec._reset_process_state()


def _usage(daily=0, monthly=0, available=True):
    return {
        "available": available,
        "daily_used_bytes": daily,
        "monthly_used_bytes": monthly,
    }


def _use(monkeypatch, **kwargs):
    monkeypatch.setattr(ec, "_usage_reader", lambda: _usage(**kwargs))


async def _admit(size, label="test"):
    return await ec.admit_transfer(size, label=label)


def test_defaults_are_normal_mode_with_one_concurrency_ceiling():
    config = ec.load_config()
    assert config.valid is True
    assert config.enabled is False
    assert config.max_transfer_bytes is None
    assert config.daily_cap_bytes is None


@pytest.mark.parametrize("raw", ["1", "true", "YES", "on"])
def test_mode_accepts_enabled_spellings(monkeypatch, raw):
    monkeypatch.setenv(ec.ENV_MODE, raw)
    assert ec.load_config().enabled is True


@pytest.mark.parametrize("raw", ["", "0", "false", "no", "off"])
def test_mode_accepts_disabled_spellings(monkeypatch, raw):
    monkeypatch.setenv(ec.ENV_MODE, raw)
    assert ec.load_config().enabled is False


def test_unknown_mode_value_is_invalid_not_silently_off(monkeypatch):
    monkeypatch.setenv(ec.ENV_MODE, "maybe")
    config = ec.load_config()
    assert config.valid is False
    assert ec.ENV_MODE in config.error


def test_malformed_or_out_of_range_limit_is_invalid(monkeypatch):
    monkeypatch.setenv(ec.ENV_EMERGENCY_MAX_MB, "12x")
    assert ec.load_config().valid is False
    monkeypatch.setenv(ec.ENV_EMERGENCY_MAX_MB, "0")
    assert ec.load_config().valid is False
    monkeypatch.setenv(ec.ENV_EMERGENCY_MAX_MB, "10")
    monkeypatch.setenv(ec.ENV_EMERGENCY_DAILY_MB, "0")
    assert ec.load_config().valid is False


def test_invalid_configuration_refuses_before_any_transfer(monkeypatch):
    monkeypatch.setenv(ec.ENV_MODE, "1")
    monkeypatch.setenv(ec.ENV_EMERGENCY_MAX_MB, "bad")
    _use(monkeypatch)
    with pytest.raises(ec.EgressEmergencyDenied) as caught:
        asyncio.run(_admit(MIB))
    assert caught.value.reason_code == ec.REFUSAL_INVALID_CONFIGURATION
    assert ec.get_status_sync()["valid"] is False


def test_emergency_mode_applies_the_default_size_limit(monkeypatch):
    monkeypatch.setenv(ec.ENV_MODE, "1")
    _use(monkeypatch)
    limit = ec.DEFAULT_EMERGENCY_MAX_MB * MIB
    with pytest.raises(ec.EgressEmergencyDenied) as caught:
        asyncio.run(_admit(limit + 1))
    assert caught.value.reason_code == ec.REFUSAL_TRANSFER_TOO_LARGE
    assert caught.value.limit_bytes == limit
    admission = asyncio.run(_admit(limit))
    try:
        assert admission.max_transfer_bytes == limit
    finally:
        admission.release()


def test_normal_mode_can_configure_an_absolute_size_limit(monkeypatch):
    monkeypatch.setenv(ec.ENV_MAX_MB, "5")
    _use(monkeypatch)
    with pytest.raises(ec.EgressEmergencyDenied) as caught:
        asyncio.run(_admit(5 * MIB + 1))
    assert caught.value.reason_code == ec.REFUSAL_TRANSFER_TOO_LARGE
    admission = asyncio.run(_admit(5 * MIB))
    admission.release()


def test_the_tighter_of_normal_and_emergency_limits_wins(monkeypatch):
    monkeypatch.setenv(ec.ENV_MODE, "1")
    monkeypatch.setenv(ec.ENV_MAX_MB, "4")
    monkeypatch.setenv(ec.ENV_EMERGENCY_MAX_MB, "10")
    config = ec.load_config()
    assert config.max_transfer_bytes == 4 * MIB


def test_the_existing_large_transfer_lease_refuses_before_download(monkeypatch):
    """Admission peeks at the governor's lease and never takes a second slot."""
    from backend.services import outbound_bandwidth_service as bw

    _use(monkeypatch)
    token = bw.acquire_large_transfer_slot("telegram_media", 10 * MIB)
    try:
        with pytest.raises(ec.EgressEmergencyDenied) as caught:
            asyncio.run(_admit(10 * MIB))
        assert caught.value.reason_code == ec.REFUSAL_CONCURRENT_TRANSFERS
        # Below the lease's own threshold is not a "large" transfer.
        small = asyncio.run(_admit(MIB))
        small.release()
    finally:
        bw.release_large_transfer_slot(token)
    large = asyncio.run(_admit(10 * MIB))
    large.release()


def test_hold_slot_acquires_and_releases_the_existing_lease(monkeypatch):
    from backend.services import outbound_bandwidth_service as bw

    _use(monkeypatch)
    admission = asyncio.run(
        ec.admit_transfer(10 * MIB, label="stt", hold_slot=True)
    )
    try:
        assert bw.large_transfers_in_flight() == 1
        with pytest.raises(ec.EgressEmergencyDenied) as caught:
            asyncio.run(ec.admit_transfer(10 * MIB, label="stt", hold_slot=True))
        assert caught.value.reason_code == ec.REFUSAL_CONCURRENT_TRANSFERS
    finally:
        admission.release()
    assert bw.large_transfers_in_flight() == 0


def test_release_is_idempotent_and_never_goes_negative(monkeypatch):
    monkeypatch.setenv(ec.ENV_MODE, "1")
    _use(monkeypatch)
    admission = asyncio.run(_admit(MIB))
    admission.release()
    admission.release()
    assert ec.get_status_sync()["process"]["inflight_bytes"] == 0


def test_daily_cap_is_evaluated_from_the_existing_ledger(monkeypatch):
    monkeypatch.setenv(ec.ENV_MODE, "1")
    cap = ec.DEFAULT_EMERGENCY_DAILY_MB * MIB
    _use(monkeypatch, daily=cap - MIB)
    with pytest.raises(ec.EgressEmergencyDenied) as caught:
        asyncio.run(_admit(2 * MIB))
    assert caught.value.reason_code == ec.REFUSAL_DAILY_BUDGET
    admission = asyncio.run(_admit(MIB))
    admission.release()


def test_normal_mode_daily_cap_can_be_configured(monkeypatch):
    monkeypatch.setenv(ec.ENV_DAILY_MB, "8")
    _use(monkeypatch, daily=7 * MIB)
    with pytest.raises(ec.EgressEmergencyDenied) as caught:
        asyncio.run(_admit(2 * MIB))
    assert caught.value.reason_code == ec.REFUSAL_DAILY_BUDGET


def test_concurrent_admissions_cannot_collectively_exceed_the_daily_cap(monkeypatch):
    """Admissions that pass preflight before any reservation still bound the cap."""
    monkeypatch.setenv(ec.ENV_DAILY_MB, "10")
    _use(monkeypatch)
    first = asyncio.run(_admit(6 * MIB))
    try:
        with pytest.raises(ec.EgressEmergencyDenied) as caught:
            asyncio.run(_admit(6 * MIB))
        assert caught.value.reason_code == ec.REFUSAL_DAILY_BUDGET
    finally:
        first.release()
    assert ec.get_status_sync()["process"]["inflight_bytes"] == 0
    replacement = asyncio.run(_admit(6 * MIB))
    replacement.release()


def test_actual_size_growth_counts_toward_the_daily_cap(monkeypatch):
    monkeypatch.setenv(ec.ENV_DAILY_MB, "10")
    _use(monkeypatch)
    first = asyncio.run(_admit(MIB))
    try:
        first.ensure_size(9 * MIB)
        with pytest.raises(ec.EgressEmergencyDenied) as caught:
            asyncio.run(_admit(2 * MIB))
        assert caught.value.reason_code == ec.REFUSAL_DAILY_BUDGET
    finally:
        first.release()
    assert ec.get_status_sync()["process"]["inflight_bytes"] == 0


def test_monthly_hard_limit_is_a_preflight_refusal(monkeypatch):
    from backend.services import outbound_bandwidth_service as bw

    _use(monkeypatch, monthly=bw.MONTHLY_HARD_LIMIT_BYTES - 1)
    with pytest.raises(ec.EgressEmergencyDenied) as caught:
        asyncio.run(_admit(2))
    assert caught.value.reason_code == ec.REFUSAL_MONTHLY_BUDGET


def test_unavailable_accounting_fails_closed_in_emergency_mode(monkeypatch):
    monkeypatch.setenv(ec.ENV_MODE, "1")
    _use(monkeypatch, available=False)
    with pytest.raises(ec.EgressEmergencyDenied) as caught:
        asyncio.run(_admit(MIB))
    assert caught.value.reason_code == ec.REFUSAL_ACCOUNTING_UNAVAILABLE


def test_unavailable_accounting_defers_to_the_governor_in_normal_mode(monkeypatch):
    _use(monkeypatch, available=False)
    admission = asyncio.run(_admit(MIB))
    admission.release()
    # The governor still fails closed at reservation time; admission adds no
    # new behaviour when no additional cap is configured.


def test_a_configured_cap_cannot_be_evaluated_without_accounting(monkeypatch):
    monkeypatch.setenv(ec.ENV_DAILY_MB, "8")
    _use(monkeypatch, available=False)
    with pytest.raises(ec.EgressEmergencyDenied) as caught:
        asyncio.run(_admit(MIB))
    assert caught.value.reason_code == ec.REFUSAL_ACCOUNTING_UNAVAILABLE


def test_an_unknown_declared_size_is_checked_again_from_real_bytes(monkeypatch):
    monkeypatch.setenv(ec.ENV_MODE, "1")
    _use(monkeypatch)
    admission = asyncio.run(_admit(0))
    try:
        with pytest.raises(ec.EgressEmergencyDenied) as caught:
            admission.ensure_size(11 * MIB)
        assert caught.value.reason_code == ec.REFUSAL_TRANSFER_TOO_LARGE
        admission.ensure_size(MIB)
    finally:
        admission.release()


def test_ensure_size_never_acquires_the_upload_boundary_lease(monkeypatch):
    """Rename acquires the lease at upload; growth must not take it twice."""
    from backend.services import outbound_bandwidth_service as bw

    _use(monkeypatch)
    admission = asyncio.run(_admit(MIB))
    try:
        admission.ensure_size(10 * MIB)
        assert bw.large_transfers_in_flight() == 0
    finally:
        admission.release()


def test_check_transfer_size_is_independent_of_slots(monkeypatch):
    monkeypatch.setenv(ec.ENV_MODE, "1")
    with pytest.raises(ec.EgressEmergencyDenied):
        ec.check_transfer_size(11 * MIB, label="deep_save")
    ec.check_transfer_size(MIB, label="deep_save")
    assert ec.get_status_sync()["process"]["active"] == 0


def test_admission_does_not_touch_the_reservation_ledger(monkeypatch):
    from backend.services import outbound_bandwidth_service as bw

    calls = []
    monkeypatch.setattr(bw, "reserve_outbound_bytes", lambda *a, **k: calls.append(a))
    _use(monkeypatch)
    admission = asyncio.run(_admit(MIB))
    admission.release()
    assert calls == []


def test_admission_and_status_never_call_render(monkeypatch):
    from backend.services import render_bandwidth_service

    calls = []
    monkeypatch.setattr(
        render_bandwidth_service, "get_render_bandwidth_usage",
        lambda *a, **k: calls.append(1),
    )
    _use(monkeypatch)
    admission = asyncio.run(_admit(MIB))
    admission.release()
    asyncio.run(ec.get_status())
    assert calls == []


def test_status_reports_limits_counters_and_trust(monkeypatch):
    from backend.services import outbound_bandwidth_service as bw

    monkeypatch.setenv(ec.ENV_MODE, "1")
    _use(monkeypatch, daily=4 * MIB)
    token = bw.acquire_large_transfer_slot("telegram_media", 10 * MIB)
    try:
        admission = asyncio.run(_admit(MIB))  # small: the lease does not apply
        admission.release()
        status = ec.get_status_sync()
        assert status["enabled"] is True
        assert status["limits"]["max_transfer_bytes"] == 10 * MIB
        assert status["process"]["active"] == 1  # the existing lease
        assert status["process"]["max_concurrent"] == 1
        assert status["process"]["admitted"] == 1
        assert status["usage"]["available"] is True
        # Small transfers remain allowed; the LARGE class is what is refused.
        assert status["transfers_allowed"] is True
        assert status["large_transfers_allowed"] is False
        assert status["refusal_reason"] == ec.REFUSAL_CONCURRENT_TRANSFERS
    finally:
        bw.release_large_transfer_slot(token)
    after = ec.get_status_sync()
    assert after["process"]["active"] == 0
    assert after["large_transfers_allowed"] is True


def test_status_reports_a_refusal_deterministically(monkeypatch):
    monkeypatch.setenv(ec.ENV_MODE, "1")
    _use(monkeypatch)
    with pytest.raises(ec.EgressEmergencyDenied):
        asyncio.run(_admit(11 * MIB))
    status = ec.get_status_sync()
    assert status["process"]["refused"] == 1
    assert status["process"]["last_refusal"] == ec.REFUSAL_TRANSFER_TOO_LARGE
    assert status["process"]["refusals"] == {ec.REFUSAL_TRANSFER_TOO_LARGE: 1}


def test_execute_save_refuses_before_any_download(monkeypatch):
    """The size decision is made before the save pipeline touches a byte."""
    from backend.services import save_service

    monkeypatch.setenv(ec.ENV_MODE, "1")
    monkeypatch.setenv(ec.ENV_EMERGENCY_MAX_MB, "1")
    _use(monkeypatch)

    class _Member:
        media = object()

    member = _Member()

    async def _resolve(client, message):
        return [member], ""

    async def _must_not_run(*args, **kwargs):
        raise AssertionError("the save pipeline ran after admission refused it")

    monkeypatch.setattr(save_service, "resolve_album_messages", _resolve)
    monkeypatch.setattr(save_service, "_deep_save_one", _must_not_run)
    monkeypatch.setattr(
        save_service, "_extract_source_media",
        lambda message, code: (None, 2 * MIB, "x.bin", None, "Document"),
    )

    outcome = asyncio.run(
        save_service.execute_save(None, 1, member, "UTC")
    )
    assert getattr(outcome, "saved", True) is False
    assert "egress containment refused" in str(outcome)


def test_release_in_a_finally_survives_an_exception(monkeypatch):
    monkeypatch.setenv(ec.ENV_MODE, "1")
    _use(monkeypatch)

    async def _use_slot():
        async with await _admit(MIB):
            raise RuntimeError("transfer failed")

    with pytest.raises(RuntimeError):
        asyncio.run(_use_slot())
    assert ec.get_status_sync()["process"]["inflight_bytes"] == 0
