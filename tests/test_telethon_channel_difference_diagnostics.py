"""Focused offline tests for channel-difference diagnostics (Telethon 1.43.0).

No network or Telegram connection is opened.  The tests use the real pinned
Telethon MessageBox through the pass-through proxy installed by
``telethon_traffic.instrument_client``.
"""
from __future__ import annotations

import asyncio
import datetime
import logging
from types import SimpleNamespace

import pytest
from telethon import TelegramClient
from telethon._updates import GapError
from telethon._updates.messagebox import (
    NO_UPDATES_TIMEOUT,
    POSSIBLE_GAP_TIMEOUT,
    MessageBox,
)
from telethon._updates.session import ChannelState, SessionState
from telethon.sessions import StringSession
from telethon.tl import functions, types

from backend.runtime import telethon_traffic as traffic

CHANNEL_ID = 987654321
SECOND_CHANNEL_ID = 123456789
PTS_VALUE = 555555


class _ChatHashes(dict):
    self_bot = False

    def extend(self, *items):
        return None


class _RequestState:
    def __init__(self, request_name: str, size: int):
        self.request = type(request_name, (), {})()
        self.data = b"p" * size


class _Packer:
    def __init__(self, items):
        self.items = list(items)

    async def get(self):
        if not self.items:
            await asyncio.sleep(0)
            return [], b""
        return self.items.pop(0)


class _Sender:
    def __init__(self, connection, items=()):
        self._connection = connection
        self._send_queue = _Packer(items)


class _TestConnection:
    def __init__(self):
        self._connected = False
        self._reader = None
        self._writer = None
        self.sent: list[bytes] = []
        self.raise_on_send: Exception | None = None

    async def _connect(self, timeout=None, ssl=None):
        self._connected = True

    async def send(self, data):
        if self.raise_on_send is not None:
            raise self.raise_on_send
        self.sent.append(data)


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _make_client(channel_ids=(CHANNEL_ID,), *, instrument: bool = True):
    client = TelegramClient(StringSession(), 1, "test-hash")
    if instrument:
        assert traffic.instrument_client(traffic.ROLE_SELF, client) is True
    message_box = client._message_box
    message_box.load(
        SessionState(0, 0, False, 100, 0, 0, 0, None),
        [ChannelState(channel_id, 10) for channel_id in channel_ids],
    )
    chat_hashes = _ChatHashes(
        {
            channel_id: SimpleNamespace(id=channel_id, hash=1234)
            for channel_id in channel_ids
        }
    )
    return client, message_box, chat_hashes


async def _make_request(message_box, chat_hashes):
    request = message_box.get_channel_difference(chat_hashes)
    assert isinstance(request, functions.updates.GetChannelDifferenceRequest)
    return request


def _channel_diff(role=traffic.ROLE_SELF):
    return traffic._channel_diff_snapshot()[role]


@pytest.mark.asyncio
async def test_inactivity_deadline_increments_only_inactivity_trigger():
    traffic._reset()
    _client, mb, hashes = _make_client()
    inner = mb._inner
    inner.map[CHANNEL_ID].deadline = asyncio.get_running_loop().time() - 1
    inner.next_deadline = CHANNEL_ID

    mb.check_deadlines()
    await _make_request(mb, hashes)

    info = _channel_diff()
    assert info["triggers"] == {
        "inactivity": 1,
        "pts_gap": 0,
        "update_channel_too_long": 0,
        "other": 0,
    }
    assert info["requests_built"] == 1
    assert info["requests_sent"] == 0


@pytest.mark.asyncio
async def test_pts_gap_timeout_increments_only_pts_gap_trigger():
    traffic._reset()
    _client, mb, hashes = _make_client()

    update = types.UpdateReadChannelInbox(
        channel_id=CHANNEL_ID,
        max_id=1,
        still_unread_count=0,
        pts=50,
    )
    mb.process_updates(
        types.Updates(
            updates=[update],
            users=[],
            chats=[],
            date=_now(),
            seq=0,
        ),
        hashes,
        [],
    )
    assert CHANNEL_ID in mb.possible_gaps
    mb.possible_gaps[CHANNEL_ID].deadline = asyncio.get_running_loop().time() - 1

    mb.check_deadlines()
    await _make_request(mb, hashes)

    info = _channel_diff()
    assert info["triggers"] == {
        "inactivity": 0,
        "pts_gap": 1,
        "update_channel_too_long": 0,
        "other": 0,
    }
    assert info["requests_built"] == 1


@pytest.mark.asyncio
async def test_update_channel_too_long_increments_only_that_trigger():
    traffic._reset()
    _client, mb, hashes = _make_client()

    mb.process_updates(
        types.Updates(
            updates=[types.UpdateChannelTooLong(channel_id=CHANNEL_ID)],
            users=[],
            chats=[],
            date=_now(),
            seq=0,
        ),
        hashes,
        [],
    )
    await _make_request(mb, hashes)

    info = _channel_diff()
    assert info["triggers"] == {
        "inactivity": 0,
        "pts_gap": 0,
        "update_channel_too_long": 1,
        "other": 0,
    }
    assert info["requests_built"] == 1


@pytest.mark.asyncio
async def test_unknown_trigger_is_counted_as_other_without_changing_request():
    traffic._reset()
    _client, mb, hashes = _make_client()
    mb.getting_diff_for.add(CHANNEL_ID)

    request = await _make_request(mb, hashes)

    assert request.channel.channel_id == CHANNEL_ID
    info = _channel_diff()
    assert info["triggers"] == {
        "inactivity": 0,
        "pts_gap": 0,
        "update_channel_too_long": 0,
        "other": 1,
    }
    assert info["requests_built"] == 1


@pytest.mark.asyncio
async def test_partial_difference_keeps_trigger_attribution_for_next_request():
    traffic._reset()
    _client, mb, hashes = _make_client()
    mb.process_updates(
        types.Updates(
            updates=[types.UpdateChannelTooLong(channel_id=CHANNEL_ID)],
            users=[],
            chats=[],
            date=_now(),
            seq=0,
        ),
        hashes,
        [],
    )
    first = await _make_request(mb, hashes)
    partial = types.updates.ChannelDifference(
        pts=20,
        new_messages=[],
        other_updates=[],
        chats=[],
        users=[],
        final=False,
    )
    mb.apply_channel_difference(first, partial, hashes)
    second = await _make_request(mb, hashes)

    assert isinstance(second, functions.updates.GetChannelDifferenceRequest)
    info = _channel_diff()
    assert info["triggers"]["update_channel_too_long"] == 2
    assert info["triggers"]["other"] == 0
    assert info["responses"]["non_empty"] == 1


@pytest.mark.asyncio
async def test_response_classification_empty_non_empty_too_long_and_buckets():
    traffic._reset()
    _client, mb, hashes = _make_client(
        channel_ids=(CHANNEL_ID, SECOND_CHANNEL_ID)
    )

    mb.getting_diff_for.update({CHANNEL_ID, SECOND_CHANNEL_ID})
    empty_request = await _make_request(mb, hashes)
    # The request may pick either active channel; mark it empty so it ends.
    entry = empty_request.channel.channel_id
    result_empty = mb.apply_channel_difference(
        empty_request,
        types.updates.ChannelDifferenceEmpty(pts=11, final=True),
        hashes,
    )
    assert result_empty == ([], [], [])

    # Re-arm the ended channel for a non-empty response with two chats.
    mb.getting_diff_for.add(entry)
    non_empty_request = await _make_request(mb, hashes)
    chats = [object(), object()]
    result_non_empty = mb.apply_channel_difference(
        non_empty_request,
        types.updates.ChannelDifference(
            pts=12,
            new_messages=[],
            other_updates=[],
            chats=chats,
            users=[],
            final=True,
        ),
        hashes,
    )
    assert result_non_empty[1] == []
    assert result_non_empty[2] == chats

    other = SECOND_CHANNEL_ID if entry == CHANNEL_ID else CHANNEL_ID
    too_long_request = await _make_request(mb, hashes)
    too_long_entry = too_long_request.channel.channel_id
    mb.apply_channel_difference(
        too_long_request,
        types.updates.ChannelDifferenceTooLong(
            dialog=SimpleNamespace(pts=77),
            messages=[],
            chats=[],
            users=[],
            final=True,
            timeout=None,
        ),
        hashes,
    )
    assert too_long_entry == other

    mb.getting_diff_for.add(other)
    unknown_request = await _make_request(mb, hashes)
    mb.apply_channel_difference(unknown_request, object(), hashes)

    info = _channel_diff()
    assert info["responses"] == {
        "empty": 1,
        "non_empty": 2,
        "too_long": 1,
        "other": 1,
    }
    assert info["sizes"]["size_0"] == 1
    assert info["sizes"]["size_2_5"] == 1


@pytest.mark.asyncio
async def test_sent_method_counter_is_separate_from_existing_rpc_categories():
    traffic._reset()
    conn = _TestConnection()
    assert traffic.instrument_connection(traffic.ROLE_SELF, conn) is True
    sender = _Sender(
        conn,
        [([_RequestState("GetChannelDifferenceRequest", 39)], b"x" * 51)],
    )
    assert traffic._instrument_sender(traffic.ROLE_SELF, sender) is True
    _batch, payload = await sender._send_queue.get()
    await conn.send(payload)

    channel = _channel_diff()
    assert channel["requests_sent"] == 1
    assert channel["requests_built"] == 0
    rpc = traffic._rpc_snapshot()["self"]
    assert rpc["total_packets"] == 1
    assert rpc["categories"]["updates_sync"]["operations"] == 1
    assert rpc["categories"]["updates_sync"]["plaintext_bytes"] == 39
    assert rpc["categories"]["updates_sync"]["exact_payload_bytes"] == 51

    # A failed send still counts the existing packet only after success; the
    # method counter also does not advance.
    traffic._reset()
    conn = _TestConnection()
    traffic.instrument_connection(traffic.ROLE_SELF, conn)
    sender = _Sender(
        conn,
        [([_RequestState("GetChannelDifferenceRequest", 39)], b"y" * 51)],
    )
    traffic._instrument_sender(traffic.ROLE_SELF, sender)
    _batch, payload = await sender._send_queue.get()
    conn.raise_on_send = ConnectionError("closed")
    with pytest.raises(ConnectionError):
        await conn.send(payload)
    assert _channel_diff()["requests_sent"] == 0
    assert traffic._rpc_snapshot()["self"]["total_packets"] == 0


@pytest.mark.asyncio
async def test_tracked_states_and_report_reset_across_intervals(caplog):
    traffic._reset()
    _client, mb, hashes = _make_client(
        channel_ids=(CHANNEL_ID, SECOND_CHANNEL_ID)
    )
    mb.process_updates(
        types.Updates(
            updates=[types.UpdateChannelTooLong(channel_id=CHANNEL_ID)],
            users=[],
            chats=[],
            date=_now(),
            seq=0,
        ),
        hashes,
        [],
    )
    await _make_request(mb, hashes)

    traffic._last_report_at = 1000.0
    with caplog.at_level(logging.INFO, logger=traffic.__name__):
        first = traffic.maybe_emit(now=1300.0)
        second = traffic.maybe_emit(now=1600.0)

    assert first is not None and second is not None
    assert first["channel_difference"]["self"]["tracked_channels"] == 2
    assert first["channel_difference"]["self"]["requests_built"] == 1
    assert first["channel_difference"]["self"]["triggers"][
        "update_channel_too_long"
    ] == 1
    assert second["channel_difference"]["self"]["requests_built"] == 0
    assert second["channel_difference"]["self"]["triggers"] == {
        "inactivity": 0,
        "pts_gap": 0,
        "update_channel_too_long": 0,
        "other": 0,
    }
    assert second["channel_difference"]["self"]["tracked_channels"] == 2
    lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("TELETHON_CHANNEL_DIFF")
    ]
    assert len(lines) == 2
    assert "role=self tracked_channels=2 requests_built=1 " in lines[0]
    assert "triggers_update_channel_too_long=1 triggers_other=0" in lines[0]
    assert "role=self tracked_channels=2 requests_built=0 " in lines[1]

    mb.map.pop(SECOND_CHANNEL_ID, None)
    traffic._last_report_at = 2000.0
    third = traffic.maybe_emit(now=2300.0)
    assert third["channel_difference"]["self"]["tracked_channels"] == 1


@pytest.mark.asyncio
async def test_missing_or_changed_message_box_internals_fail_safely():
    traffic._reset()
    class _ClientWithoutBox:
        _connection = _TestConnection

        def __init__(self):
            self._sender = None

    client = _ClientWithoutBox()
    assert traffic.instrument_client(traffic.ROLE_SELF, client) is True
    assert not hasattr(client, "_message_box")

    class _UnsupportedBox:
        map = {}

        def is_empty(self):
            return True

    class _ClientWithChangedBox(_ClientWithoutBox):
        def __init__(self):
            super().__init__()
            self._message_box = _UnsupportedBox()

    changed = _ClientWithChangedBox()
    assert traffic.instrument_client(traffic.ROLE_SELF, changed) is True
    assert isinstance(changed._message_box, _UnsupportedBox)
    assert changed._message_box.is_empty() is True

    # A map that changes after wrapping is reported as unavailable, not raised.
    client2, mb, _hashes = _make_client()
    mb._inner.map = None
    assert mb.tracked_channel_count() is None
    assert _channel_diff()["instrument_errors"] >= 1


@pytest.mark.asyncio
async def test_no_identifiers_or_values_enter_diagnostic_output(caplog):
    traffic._reset()
    _client, mb, hashes = _make_client()
    mb.process_updates(
        types.Updates(
            updates=[types.UpdateChannelTooLong(channel_id=CHANNEL_ID)],
            users=[],
            chats=[],
            date=_now(),
            seq=0,
        ),
        hashes,
        [],
    )
    request = await _make_request(mb, hashes)
    assert request.pts == 10
    mb.apply_channel_difference(
        request,
        types.updates.ChannelDifferenceEmpty(pts=PTS_VALUE, final=True),
        hashes,
    )
    traffic._last_report_at = 1000.0
    with caplog.at_level(logging.INFO, logger=traffic.__name__):
        traffic.maybe_emit(now=1300.0)

    emitted = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name == traffic.__name__
    )
    assert "TELETHON_CHANNEL_DIFF" in emitted
    assert str(CHANNEL_ID) not in emitted
    assert str(PTS_VALUE) not in emitted
    assert str(SECOND_CHANNEL_ID) not in emitted
    assert "channel_id" not in emitted
    assert "pts=" not in emitted


@pytest.mark.asyncio
async def test_instrumentation_preserves_message_box_results_and_errors():
    traffic._reset()
    assert NO_UPDATES_TIMEOUT == 900
    assert POSSIBLE_GAP_TIMEOUT == 0.5

    _plain_client, plain, plain_hashes = _make_client(instrument=False)
    _client, observed, observed_hashes = _make_client(instrument=True)
    assert isinstance(observed, traffic._MessageBoxProxy)

    plain_update = types.UpdateChannelTooLong(channel_id=CHANNEL_ID)
    observed_update = types.UpdateChannelTooLong(channel_id=CHANNEL_ID)
    plain_result = plain.process_updates(
        types.Updates(
            updates=[plain_update],
            users=[],
            chats=[],
            date=_now(),
            seq=0,
        ),
        plain_hashes,
        [],
    )
    observed_result = observed.process_updates(
        types.Updates(
            updates=[observed_update],
            users=[],
            chats=[],
            date=_now(),
            seq=0,
        ),
        observed_hashes,
        [],
    )
    assert plain_result == observed_result == ([], [])
    assert plain.getting_diff_for == observed.getting_diff_for == {CHANNEL_ID}

    plain_request = plain.get_channel_difference(plain_hashes)
    observed_request = observed.get_channel_difference(observed_hashes)
    assert type(plain_request) is type(observed_request)
    assert plain_request.channel.channel_id == observed_request.channel.channel_id
    assert plain_request.pts == observed_request.pts
    assert plain_request.limit == observed_request.limit
    assert plain_request.force == observed_request.force

    plain_diff = types.updates.ChannelDifferenceEmpty(pts=11, final=True)
    observed_diff = types.updates.ChannelDifferenceEmpty(pts=11, final=True)
    assert plain.apply_channel_difference(
        plain_request, plain_diff, plain_hashes
    ) == ([], [], [])
    assert observed.apply_channel_difference(
        observed_request, observed_diff, observed_hashes
    ) == ([], [], [])
    assert plain.getting_diff_for == observed.getting_diff_for == set()
    assert plain.map[CHANNEL_ID].pts == observed.map[CHANNEL_ID].pts == 11

    plain_other = _make_client(instrument=False)[1]
    observed_other = _make_client(instrument=True)[1]
    with pytest.raises(GapError):
        plain_other.process_updates(types.UpdatesTooLong(), plain_hashes, [])
    with pytest.raises(GapError):
        observed_other.process_updates(types.UpdatesTooLong(), observed_hashes, [])
    assert plain_other.getting_diff_for == observed_other.getting_diff_for

    # The wrapper never replaces the underlying MessageBox object.
    assert isinstance(plain, MessageBox)
    assert isinstance(observed._inner, MessageBox)
