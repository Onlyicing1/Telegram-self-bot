"""Large governed uploads are bounded to one in flight.

The monthly ledger bounds a month; it cannot stop two large uploads from
running at once and doubling an hourly egress spike. These tests pin the
process-wide admission bound itself: small payloads are untouched, the second
large transfer is a bounded policy refusal (never a wait, never a silent drop),
and a slot belongs to its transfer until that transfer exits — never to a timer
that a slow transfer could outlive.
"""
from __future__ import annotations

import asyncio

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
    assert caught.value.in_flight == 1
    assert bw.large_transfers_in_flight() == 1

    bw.release_large_transfer_slot(token)
    assert bw.large_transfers_in_flight() == 0


def test_a_second_transfer_is_admitted_once_the_first_one_exits():
    with bw.large_transfer_slot("telegram_media", LARGE) as first:
        assert first is not None
        with pytest.raises(bw.OutboundTransferBusyError):
            bw.acquire_large_transfer_slot("telegram_media", LARGE)

    assert bw.large_transfers_in_flight() == 0
    with bw.large_transfer_slot("telegram_media", LARGE) as second:
        assert second is not None and second != first
        assert bw.large_transfers_in_flight() == 1


def test_a_long_running_transfer_keeps_its_slot_for_its_whole_duration():
    # No elapsed-time substitute exists on purpose: a held slot must never be
    # reclaimed by a clock, so repeated admission attempts over many turns of
    # the transfer still see exactly one in flight.
    with bw.large_transfer_slot("telegram_media", LARGE):
        for _ in range(5):
            assert bw.large_transfers_in_flight() == 1
            with pytest.raises(bw.OutboundTransferBusyError):
                bw.acquire_large_transfer_slot("telegram_media", LARGE)

    # The module has no lease/prune mechanism left that could expire an active
    # slot and quietly admit a second transfer.
    assert not hasattr(bw, "TRANSFER_SLOT_LEASE_SECONDS")
    assert not hasattr(bw, "_prune_transfer_slots_locked")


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


@pytest.mark.asyncio
async def test_cancellation_releases_the_slot():
    entered = asyncio.Event()

    async def _transfer():
        with bw.large_transfer_slot("telegram_media", LARGE):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(_transfer())
    await asyncio.wait_for(entered.wait(), 5)
    assert bw.large_transfers_in_flight() == 1

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert bw.large_transfers_in_flight() == 0
    assert bw.acquire_large_transfer_slot("telegram_media", LARGE) is not None


def test_a_small_transfer_is_never_blocked_by_a_large_one():
    with bw.large_transfer_slot("telegram_media", LARGE):
        assert bw.large_transfers_in_flight() == 1
        assert bw.acquire_large_transfer_slot("telegram_media", LARGE - 1) is None
        assert bw.acquire_large_transfer_slot("text", 32) is None


def test_the_refusal_is_content_free_and_says_how_to_recover():
    token = bw.acquire_large_transfer_slot("telegram_media", LARGE)
    try:
        with pytest.raises(bw.OutboundTransferBusyError) as caught:
            bw.acquire_large_transfer_slot("telegram_media", LARGE)
    finally:
        bw.release_large_transfer_slot(token)

    message = str(caught.value)
    assert "already in flight" in message
    assert "retry when it finishes" in message
    assert caught.value.reason_code == "large_transfer_already_in_flight"
    assert "secret" not in message.lower()
    assert "filename" not in message.lower()
