"""Focused offline tests for Telethon stream byte instrumentation.

The transport tests use a local loopback server with real TCPFull framing.
They never open a connection to Telegram.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import struct
import threading
import time
from types import SimpleNamespace
from zlib import crc32

import pytest
from telethon import TelegramClient
from telethon.network.connection.tcpfull import ConnectionTcpFull
from telethon.sessions import StringSession

from backend.runtime import telethon_traffic as traffic

_LOGGERS = {
    "telethon.network.connection.connection": logging.getLogger(
        "test.telethon.traffic"
    )
}


def _frame(payload: bytes, seq: int = 0) -> bytes:
    body = struct.pack("<ii", len(payload) + 12, seq) + payload
    return body + struct.pack("<I", crc32(body))


async def _read_frame(reader: asyncio.StreamReader) -> bytes:
    header = await reader.readexactly(8)
    length, _seq = struct.unpack("<ii", header)
    body = await reader.readexactly(length - 8)
    return body[:-4]


async def _finish(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()


@contextlib.asynccontextmanager
async def _server(handler):
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield port
    finally:
        server.close()
        await server.wait_closed()


async def _keep_open_until_client_closes(reader: asyncio.StreamReader) -> None:
    with contextlib.suppress(Exception):
        await reader.read(1)


@pytest.mark.asyncio
async def test_outbound_and_inbound_count_framed_stream_bytes():
    traffic._reset()
    received = asyncio.get_running_loop().create_future()

    async def handler(reader, writer):
        try:
            payload = await _read_frame(reader)
            received.set_result(payload)
            writer.write(_frame(b"i" * 7, seq=1))
            await writer.drain()
            await _keep_open_until_client_closes(reader)
        except Exception:
            pass
        finally:
            await _finish(writer)

    async with _server(handler) as port:
        conn = ConnectionTcpFull("127.0.0.1", port, 2, loggers=_LOGGERS)
        assert traffic.instrument_connection(traffic.ROLE_SELF, conn) is True
        await conn.connect()
        try:
            await conn.send(b"o" * 13)
            assert await asyncio.wait_for(received, timeout=3) == b"o" * 13
            assert await asyncio.wait_for(conn.recv(), timeout=3) == b"i" * 7
            snapshot = traffic._snapshot()
            assert snapshot["self"] == {
                "outbound_bytes": 13 + 12,
                "inbound_bytes": 7 + 12,
            }
            assert snapshot["helper"] == {
                "outbound_bytes": 0,
                "inbound_bytes": 0,
            }
        finally:
            await conn.disconnect()


@pytest.mark.asyncio
async def test_self_and_helper_roles_are_counted_separately():
    traffic._reset()

    async def handler(reader, writer):
        try:
            payload = await _read_frame(reader)
            writer.write(_frame(b"r" * (len(payload) + 1), seq=1))
            await writer.drain()
            await _keep_open_until_client_closes(reader)
        except Exception:
            pass
        finally:
            await _finish(writer)

    async with _server(handler) as port:
        self_conn = ConnectionTcpFull("127.0.0.1", port, 2, loggers=_LOGGERS)
        helper_conn = ConnectionTcpFull("127.0.0.1", port, 2, loggers=_LOGGERS)
        assert traffic.instrument_connection(traffic.ROLE_SELF, self_conn) is True
        assert (
            traffic.instrument_connection(traffic.ROLE_HELPER, helper_conn)
            is True
        )

        async def exchange(conn, payload):
            await conn.connect()
            try:
                await conn.send(payload)
                return await asyncio.wait_for(conn.recv(), timeout=3)
            finally:
                await conn.disconnect()

        self_result, helper_result = await asyncio.gather(
            exchange(self_conn, b"self"),
            exchange(helper_conn, b"helper123"),
        )
        assert self_result == b"rrrrr"
        assert helper_result == b"rrrrrrrrrr"

        snapshot = traffic._snapshot()
        assert snapshot["self"] == {
            "outbound_bytes": 4 + 12,
            "inbound_bytes": 5 + 12,
        }
        assert snapshot["helper"] == {
            "outbound_bytes": 9 + 12,
            "inbound_bytes": 10 + 12,
        }


@pytest.mark.asyncio
async def test_reconnect_reinstalls_counters_on_new_streams_without_duplicates():
    traffic._reset()
    seen_payloads = []
    connection_count = 0

    async def handler(reader, writer):
        nonlocal connection_count
        try:
            payload = await _read_frame(reader)
            seen_payloads.append(payload)
            connection_count += 1
            response = bytes([connection_count]) * (5 + connection_count)
            writer.write(_frame(response, seq=1))
            await writer.drain()
            await _keep_open_until_client_closes(reader)
        except Exception:
            pass
        finally:
            await _finish(writer)

    async with _server(handler) as port:
        conn = ConnectionTcpFull("127.0.0.1", port, 2, loggers=_LOGGERS)
        assert traffic.instrument_connection(traffic.ROLE_SELF, conn) is True

        await conn.connect()
        await conn.send(b"first")
        assert await asyncio.wait_for(conn.recv(), timeout=3) == b"\x01" * 6
        await conn.disconnect()

        await conn.connect()
        try:
            await conn.send(b"second!")
            assert await asyncio.wait_for(conn.recv(), timeout=3) == b"\x02" * 7
            snapshot = traffic._snapshot()
            assert seen_payloads == [b"first", b"second!"]
            assert snapshot["self"] == {
                "outbound_bytes": (5 + 12) + (7 + 12),
                "inbound_bytes": (6 + 12) + (7 + 12),
            }
        finally:
            await conn.disconnect()


@pytest.mark.asyncio
async def test_instrumenting_live_connection_counts_the_current_stream():
    traffic._reset()

    async def handler(reader, writer):
        try:
            payload = await _read_frame(reader)
            writer.write(_frame(payload, seq=1))
            await writer.drain()
            await _keep_open_until_client_closes(reader)
        except Exception:
            pass
        finally:
            await _finish(writer)

    async with _server(handler) as port:
        conn = ConnectionTcpFull("127.0.0.1", port, 2, loggers=_LOGGERS)
        await conn.connect()
        try:
            assert traffic.instrument_connection(traffic.ROLE_SELF, conn) is True
            await conn.send(b"live")
            assert await asyncio.wait_for(conn.recv(), timeout=3) == b"live"
            assert traffic._snapshot()["self"] == {
                "outbound_bytes": 4 + 12,
                "inbound_bytes": 4 + 12,
            }
        finally:
            await conn.disconnect()


@pytest.mark.asyncio
async def test_client_connection_class_is_counted_and_set_proxy_stays_valid():
    traffic._reset()
    client = TelegramClient(StringSession(), 12345, "test-hash")
    assert isinstance(client._connection, type)
    assert traffic.instrument_client(traffic.ROLE_SELF, client) is True

    wrapped = client._connection
    assert isinstance(wrapped, type)
    assert issubclass(wrapped, ConnectionTcpFull)
    assert wrapped._lifeos_traffic_class_role == traffic.ROLE_SELF
    assert traffic.instrument_client(traffic.ROLE_SELF, client) is True
    assert client._connection is wrapped
    assert traffic.instrument_client(traffic.ROLE_HELPER, client) is False

    # The existing Telethon set_proxy path calls issubclass(self._connection, ...).
    client.set_proxy(None)

    first = wrapped("127.0.0.1", 443, 2, loggers=_LOGGERS)
    second = wrapped("127.0.0.1", 443, 4, loggers=_LOGGERS)
    assert first is not second
    assert first._lifeos_traffic_role == traffic.ROLE_SELF
    assert second._lifeos_traffic_role == traffic.ROLE_SELF
    assert traffic.instrument_connection(traffic.ROLE_SELF, first) is True
    assert traffic.instrument_connection(traffic.ROLE_HELPER, first) is False


@pytest.mark.asyncio
async def test_factory_created_connection_counts_exactly_once():
    traffic._reset()

    async def handler(reader, writer):
        try:
            payload = await _read_frame(reader)
            writer.write(_frame(b"z" * 3, seq=1))
            await writer.drain()
            await _keep_open_until_client_closes(reader)
        except Exception:
            pass
        finally:
            await _finish(writer)

    async with _server(handler) as port:
        client = TelegramClient(StringSession(), 12345, "test-hash")
        assert traffic.instrument_client(traffic.ROLE_SELF, client) is True
        conn = client._connection("127.0.0.1", port, 2, loggers=_LOGGERS)
        await conn.connect()
        try:
            await conn.send(b"factory")
            assert await asyncio.wait_for(conn.recv(), timeout=3) == b"zzz"
            assert traffic._snapshot()["self"] == {
                "outbound_bytes": 7 + 12,
                "inbound_bytes": 3 + 12,
            }
        finally:
            await conn.disconnect()


@pytest.mark.asyncio
async def test_cdn_client_connections_use_the_parent_role_once():
    traffic._reset()

    class _FakeClient:
        _connection = ConnectionTcpFull

        def __init__(self):
            self._sender = type("Sender", (), {"_connection": None})()

    class _CdnHost(_FakeClient):
        def __init__(self):
            super().__init__()
            self.cdn_client = _FakeClient()

        async def _get_cdn_client(self, cdn_redirect):
            return self.cdn_client

    host = _CdnHost()
    assert traffic.instrument_client(traffic.ROLE_SELF, host) is True
    cdn_client = await host._get_cdn_client(object())
    assert cdn_client is host.cdn_client
    assert isinstance(cdn_client._connection, type)
    assert issubclass(cdn_client._connection, ConnectionTcpFull)
    conn = cdn_client._connection("127.0.0.1", 443, 2, loggers=_LOGGERS)
    assert conn._lifeos_traffic_role == traffic.ROLE_SELF
    assert traffic.instrument_client(traffic.ROLE_HELPER, cdn_client) is False


@pytest.mark.asyncio
async def test_failed_writer_does_not_count_and_propagates():
    traffic._reset()

    class _BrokenWriter:
        def write(self, data):
            raise ConnectionError("closed")

    class _BrokenConnection:
        def __init__(self):
            self._connected = False
            self._reader = None
            self._writer = None

        async def _connect(self, timeout=None, ssl=None):
            self._writer = _BrokenWriter()
            self._connected = True

    conn = _BrokenConnection()
    assert traffic.instrument_connection(traffic.ROLE_SELF, conn) is True
    await conn._connect()
    with pytest.raises(ConnectionError):
        conn._writer.write(b"never written")
    assert traffic._snapshot()["self"]["outbound_bytes"] == 0


def test_interval_aggregation_and_reset(caplog):
    traffic._reset()
    traffic._add(traffic.ROLE_SELF, "outbound_bytes", 120)
    traffic._add(traffic.ROLE_SELF, "inbound_bytes", 30)
    traffic._add(traffic.ROLE_HELPER, "outbound_bytes", 5)
    traffic._add(traffic.ROLE_HELPER, "inbound_bytes", 45)
    traffic._last_report_at = 1000.0

    assert traffic.maybe_emit(now=1299.9) is None
    assert traffic._snapshot()["self"]["outbound_bytes"] == 120

    with caplog.at_level(logging.INFO, logger=traffic.__name__):
        snapshot = traffic.maybe_emit(now=1300.0)
        assert traffic.maybe_emit(now=1301.0) is None

    assert snapshot is not None
    assert snapshot["interval_s"] == pytest.approx(300.0)
    assert snapshot["outbound_bytes"] == 125
    assert snapshot["inbound_bytes"] == 75
    lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("TELETHON_TRAFFIC")
    ]
    assert lines == [
        "TELETHON_TRAFFIC interval_s=300.0 outbound_bytes=125 "
        "inbound_bytes=75 total_bytes=200 self_outbound_bytes=120 "
        "self_inbound_bytes=30 helper_outbound_bytes=5 "
        "helper_inbound_bytes=45"
    ]
    assert traffic._snapshot() == {
        "self": {"outbound_bytes": 0, "inbound_bytes": 0},
        "helper": {"outbound_bytes": 0, "inbound_bytes": 0},
    }

    traffic._add(traffic.ROLE_HELPER, "inbound_bytes", 9)
    second = traffic.maybe_emit(now=1600.0)
    assert second is not None
    assert second["outbound_bytes"] == 0
    assert second["inbound_bytes"] == 9
    assert traffic._snapshot()["helper"]["inbound_bytes"] == 0


@pytest.mark.asyncio
async def test_log_contains_only_bounded_byte_totals(caplog):
    traffic._reset()
    secret_out = b"secret-outbound-payload-7f31c9"
    secret_in = b"secret-inbound-payload-9a02e4"

    async def handler(reader, writer):
        try:
            await _read_frame(reader)
            writer.write(_frame(secret_in, seq=1))
            await writer.drain()
            await _keep_open_until_client_closes(reader)
        except Exception:
            pass
        finally:
            await _finish(writer)

    async with _server(handler) as port:
        conn = ConnectionTcpFull("127.0.0.1", port, 2, loggers=_LOGGERS)
        traffic.instrument_connection(traffic.ROLE_SELF, conn)
        await conn.connect()
        try:
            await conn.send(secret_out)
            assert await asyncio.wait_for(conn.recv(), timeout=3) == secret_in
            traffic._last_report_at = 2000.0
            with caplog.at_level(logging.INFO, logger=traffic.__name__):
                traffic.maybe_emit(now=2300.0)
        finally:
            await conn.disconnect()

    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == traffic.__name__
    ]
    assert len(messages) == 2
    assert messages[0] == (
        f"TELETHON_TRAFFIC interval_s=300.0 outbound_bytes={len(secret_out) + 12} "
        f"inbound_bytes={len(secret_in) + 12} "
        f"total_bytes={len(secret_out) + len(secret_in) + 24} "
        f"self_outbound_bytes={len(secret_out) + 12} "
        f"self_inbound_bytes={len(secret_in) + 12} "
        "helper_outbound_bytes=0 helper_inbound_bytes=0"
    )
    assert messages[1] == (
        f"TELETHON_RPC_ATTRIBUTION interval_s=300.0 role=self "
        f"total_payload_bytes={len(secret_out)} total_packets=1 "
        "exact_payload_bytes=0 estimated_payload_bytes=0 mixed_batches=0 "
        f"mixed_payload_bytes=0 unclassified_payload_bytes={len(secret_out)} "
        "categories=- note=encrypted_mtproto_payload_excludes_tcpfull_framing_tls_tcpip"
    )
    assert secret_out.decode() not in caplog.text
    assert secret_in.decode() not in caplog.text


def test_client_without_a_connection_factory_is_not_changed():
    traffic._reset()
    client = object()
    assert traffic.instrument_client(traffic.ROLE_SELF, client) is False
    assert traffic._snapshot()["self"]["outbound_bytes"] == 0


def test_both_client_factories_instrument_before_connecting():
    from backend.bot import client as self_client
    from backend.helper import client as helper_client

    self_source = inspect.getsource(self_client.build_client)
    helper_source = inspect.getsource(helper_client.build_helper)

    assert self_source.index("instrument_client") < self_source.index(
        "await asyncio.wait_for(client.connect()"
    )
    assert helper_source.index("instrument_client") < helper_source.index(
        "await asyncio.wait_for(client.connect()"
    )


def test_diagnostics_loop_emits_the_traffic_report():
    from backend.runtime import diagnostics

    source = inspect.getsource(diagnostics._diagnostics_loop)
    assert "_emit_telethon_traffic()" in source


# ── RPC category attribution ────────────────────────────────────────────────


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


@pytest.mark.asyncio
async def test_rpc_attribution_exact_estimated_unclassified_and_sanitized_log(caplog):
    traffic._reset()
    conn = _TestConnection()
    assert traffic.instrument_connection(traffic.ROLE_SELF, conn) is True
    sender = _Sender(
        conn,
        [
            ([_RequestState("SendMessageRequest", 40)], b"a" * 60),
            (
                [
                    _RequestState("SendMessageRequest", 10),
                    _RequestState("GetHistoryRequest", 30),
                ],
                b"b" * 100,
            ),
        ],
    )
    assert traffic.instrument_client(traffic.ROLE_SELF, sender) is False
    assert traffic._instrument_sender(traffic.ROLE_SELF, sender) is True

    _batch, payload = await sender._send_queue.get()
    await conn.send(payload)
    _batch, payload = await sender._send_queue.get()
    await conn.send(payload)
    await conn.send(b"c" * 7)  # direct raw send without a queued RPC batch

    snapshot = traffic._rpc_snapshot()["self"]
    assert snapshot["total_payload_bytes"] == 167
    assert snapshot["total_packets"] == 3
    assert snapshot["mixed_batches"] == 1
    assert snapshot["mixed_payload_bytes"] == 100
    assert snapshot["unclassified_payload_bytes"] == 7
    send_bucket = snapshot["categories"]["message_send"]
    assert send_bucket == {
        "operations": 2,
        "plaintext_bytes": 50,
        "exact_payload_bytes": 60,
        "estimated_payload_bytes": 25,
    }
    history_bucket = snapshot["categories"]["history"]
    assert history_bucket == {
        "operations": 1,
        "plaintext_bytes": 30,
        "exact_payload_bytes": 0,
        "estimated_payload_bytes": 75,
    }
    total = (
        sum(b["exact_payload_bytes"] for b in snapshot["categories"].values())
        + sum(b["estimated_payload_bytes"] for b in snapshot["categories"].values())
        + snapshot["unclassified_payload_bytes"]
    )
    assert total == snapshot["total_payload_bytes"]

    traffic._last_report_at = 1000.0
    with caplog.at_level(logging.INFO, logger=traffic.__name__):
        emitted = traffic.maybe_emit(now=1300.0)
    assert emitted is not None
    assert emitted["rpc"]["self"]["total_payload_bytes"] == 167
    rpc_lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("TELETHON_RPC_ATTRIBUTION")
    ]
    assert len(rpc_lines) == 1
    line = rpc_lines[0]
    assert "total_payload_bytes=167 total_packets=3 exact_payload_bytes=60 " in line
    assert "estimated_payload_bytes=100 mixed_batches=1 mixed_payload_bytes=100 " in line
    assert "unclassified_payload_bytes=7" in line
    assert "message_send:ops=2,plaintext_bytes=50,exact_payload_bytes=60,estimated_payload_bytes=25" in line
    assert "b" * 50 not in caplog.text
    assert traffic._rpc_snapshot()["self"]["total_payload_bytes"] == 0


@pytest.mark.asyncio
async def test_failed_send_does_not_count_rpc_payload():
    traffic._reset()
    conn = _TestConnection()
    traffic.instrument_connection(traffic.ROLE_SELF, conn)
    sender = _Sender(conn, [([_RequestState("SendMessageRequest", 20)], b"d" * 30)])
    traffic._instrument_sender(traffic.ROLE_SELF, sender)
    _batch, payload = await sender._send_queue.get()
    conn.raise_on_send = ConnectionError("closed")
    with pytest.raises(ConnectionError):
        await conn.send(payload)
    assert traffic._rpc_snapshot()["self"]["total_payload_bytes"] == 0
    assert traffic._rpc_snapshot()["self"]["total_packets"] == 0


def test_rpc_batch_queue_and_categories_are_bounded():
    traffic._reset()
    conn = _TestConnection()
    traffic.instrument_connection(traffic.ROLE_SELF, conn)
    sender = _Sender(conn)
    for index in range(1000):
        name = f"Synthetic{index % 17}Request"
        traffic._remember_batch(sender, [_RequestState(name, index % 7)])
    pending = getattr(conn, traffic._PENDING_BATCH_ATTR)
    assert len(pending) == traffic._MAX_PENDING_BATCHES
    for index in range(500):
        traffic._record_sent_payload(
            traffic.ROLE_SELF,
            11,
            {"message_send": (1, 5), "unknown_request": (2, 20)},
        )
    snapshot = traffic._rpc_snapshot()["self"]
    assert tuple(snapshot["categories"]) == traffic.RPC_CATEGORIES
    assert set(snapshot["categories"]) == set(traffic.RPC_CATEGORIES)
    assert snapshot["categories"]["other"]["operations"] == 1000
    assert snapshot["total_packets"] == 500


def test_rpc_attribution_is_thread_safe_and_bounded_overhead(caplog):
    traffic._reset()

    def worker():
        for _ in range(200):
            traffic._record_sent_payload(traffic.ROLE_SELF, 2, None)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    snapshot = traffic._rpc_snapshot()["self"]
    assert snapshot["total_packets"] == 800
    assert snapshot["total_payload_bytes"] == 1600
    assert snapshot["unclassified_payload_bytes"] == 1600

    traffic._reset()
    started = time.perf_counter()
    for _ in range(5000):
        traffic._record_sent_payload(
            traffic.ROLE_SELF, 100, {"message_send": (1, 90)}
        )
    elapsed = time.perf_counter() - started
    snapshot = traffic._rpc_snapshot()["self"]
    assert snapshot["total_packets"] == 5000
    assert snapshot["categories"]["message_send"]["exact_payload_bytes"] == 500000
    assert elapsed < 2.0
    assert [r for r in caplog.records if r.name == traffic.__name__] == []


@pytest.mark.asyncio
async def test_exported_sender_from_existing_client_is_instrumented():
    traffic._reset()
    exported = _Sender(None)

    class _FakeClient:
        _connection = ConnectionTcpFull

        def __init__(self):
            self._sender = _Sender(None)
            self.exported = exported

        async def _create_exported_sender(self, dc_id):
            return self.exported

    client = _FakeClient()
    assert traffic.instrument_client(traffic.ROLE_SELF, client) is True
    sender = await client._create_exported_sender(2)
    assert sender is exported
    assert getattr(sender, traffic._RPC_SENDER_MARKER, None) == traffic.ROLE_SELF
    assert getattr(client, traffic._RPC_EXPORTED_MARKER, None) == traffic.ROLE_SELF
