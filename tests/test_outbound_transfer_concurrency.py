"""Large governed uploads are bounded to one in flight.

The monthly ledger bounds a month; it cannot stop two large uploads from
running at once and doubling an hourly egress spike. These tests pin the
process-wide, lease-based admission bound itself: small payloads are untouched,
the second large transfer is a bounded policy refusal (never a wait, never a
silent drop), and the slot is always returned.
"""
from __future__ import annotations

import pytest

from backend.services import outbound_bandwidth_service as bw

LARGE = bw.LARGE_TRANSFER_MIN_BYTES


@pytest.fixture(autouse=True)
def _clean_slots():
    bw._transfer_slots.clear()
    yield
    bw._transfer_slots.clear()


def test_a_small_payload_never_takes_a_slot():
    token = bw.acquire_large_transfer_slot("telegram_media", LARGE - 1)

    assert token is None
    assert bw.large_transfers_in_flight() == 0


def test_a_text_sized_payload_is_never_bounded():
    token = bw.acquire_large_transfer_slot("text", bw.TEXT_EXEMPT_MAX_BYTES)

    assert token is None
    assert bw.large_transfers_in_flight() == 0


def test_one_large_transfer_is_admitted_and_a_second_is_refused():
    token = bw.acquire_large_transfer_slot("telegram_media", LARGE)
    assert token is not None
    assert bw.large_transfers_in_flight() == 1

    with pytest.raises(bw.OutboundTransferBusyError) as caught:
        bw.acquire_large_transfer_slot("telegram_media", 2 * LARGE)

    assert caught.value.reason_code == bw.REFUSAL_TRANSFER_BUSY
    assert isinstance(caught.value, bw.OutboundBandwidthPolicyError)
    assert bw.large_transfers_in_flight() == 1

    bw.release_large_transfer_slot(token)
    assert bw.large_transfers_in_flight() == 0
    assert bw.acquire_large_transfer_slot("telegram_media", LARGE) is not None


def test_the_slot_is_released_when_the_transfer_raises():
    with pytest.raises(RuntimeError):
        with bw.large_transfer_slot("telegram_media", LARGE):
            assert bw.large_transfers_in_flight() == 1
            raise RuntimeError("upload failed")

    assert bw.large_transfers_in_flight() == 0


def test_a_finished_transfer_releases_its_slot_automatically():
    with bw.large_transfer_slot("telegram_media", LARGE):
        assert bw.large_transfers_in_flight() == 1

    assert bw.large_transfers_in_flight() == 0


def test_an_expired_lease_cannot_hold_the_bound_forever(monkeypatch):
    clock = {"now": 1000.0}
    monkeypatch.setattr(bw.time, "monotonic", lambda: clock["now"])

    first = bw.acquire_large_transfer_slot("telegram_media", LARGE)
    # A crashed/cancelled transfer never released its slot; the lease reclaims
    # it instead of blocking the bound forever.
    clock["now"] += bw.TRANSFER_SLOT_LEASE_SECONDS + 1
    second = bw.acquire_large_transfer_slot("telegram_media", LARGE)

    assert first is not None
    assert second is not None and second != first
    assert bw.large_transfers_in_flight() == 1


def test_the_refusal_is_content_free_and_says_how_to_recover():
    token = bw.acquire_large_transfer_slot("telegram_media", LARGE)
    try:
        with pytest.raises(bw.OutboundTransferBusyError) as caught:
            bw.acquire_large_transfer_slot("telegram_media", LARGE)
    finally:
        bw.release_large_transfer_slot(token)

    message = str(caught.value)
    assert "retry when it finishes" in message
    assert "secret" not in message.lower()
    assert "filename" not in message.lower()
