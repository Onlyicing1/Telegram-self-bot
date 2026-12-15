"""Focused tests for the Telethon transport byte instrumentation."""
from __future__ import annotations

import inspect
import logging

import pytest
from telethon.network.connection.tcpfull import ConnectionTcpFull

from backend.runtime import telethon_traffic as traffic

_LOGGERS = {
    "telethon.network.connection.connection": logging.getLogger(
        "test.telethon.traffic"
    )
}


def _connection() -> ConnectionTcpFull:
    return ConnectionTcpFull("127.0.0.1", 443, 2, loggers=_LOGGERS)


class _FakeSender:
    def __init__(self) -> None:
        self._connection = None

    async def connect(self, connection):
        self._connection = connection
        return True


class _FakeClient:
    _connection = ConnectionTcpFull

    def __init__(self) -> None:
        self._sender = _FakeSender()


class _CdnHost(_FakeClient):
    def __init__(self) -> None:
        super().__init__()
        self.cdn_client = _FakeClient()

    async def _get_cdn_client(self, cdn_redirect):
        return self.cdn_client


@pytest.mark.asyncio
async def test_outbound_and_inbound_counted_independently():
    traffic._reset()
    conn = _connection()
    assert traffic.instrument_connection(traffic.ROLE_SELF, conn) is True
    conn._connected = True

    await conn.send(b"o" * 13)
    assert traffic._snapshot()["self"] == {
        "outbound_bytes": 13,
        "inbound_bytes": 0,
    }

    await conn._recv_queue.put((b"i" * 7, None))
    assert await conn.recv() == b"i" * 7
    assert traffic._snapshot()["self"] == {
        "outbound_bytes": 13,
        "inbound_bytes": 7,
    }


@pytest.mark.asyncio
async def test_factory_wraps_every_connection_once():
    traffic._reset()
    client = _FakeClient()
    assert traffic.instrument_client(traffic.ROLE_SELF, client) is True

    first = client._connection("127.0.0.1", 443, 2, loggers=_LOGGERS)
    second = client._connection("127.0.0.1", 443, 4, loggers=_LOGGERS)
    assert first is not second
    assert first._lifeos_traffic_role == traffic.ROLE_SELF
    assert second._lifeos_traffic_role == traffic.ROLE_SELF

    first._connected = True
    second._connected = True
    await first.send(b"a" * 3)
    first._send_queue.get_nowait()
    await second.send(b"b" * 4)
    second._send_queue.get_nowait()
    assert traffic._snapshot()["self"]["outbound_bytes"] == 7

    # Re-instrumenting the client and the same connection must not double count.
    assert traffic.instrument_client(traffic.ROLE_SELF, client) is True
    assert traffic.instrument_connection(traffic.ROLE_SELF, first) is True
    await first.send(b"c" * 2)
    first._send_queue.get_nowait()
    assert traffic._snapshot()["self"]["outbound_bytes"] == 9


@pytest.mark.asyncio
async def test_a_connection_is_counted_for_exactly_one_role():
    traffic._reset()
    conn = _connection()
    assert traffic.instrument_connection(traffic.ROLE_SELF, conn) is True
    assert traffic.instrument_connection(traffic.ROLE_HELPER, conn) is False
    conn._connected = True
    await conn.send(b"x" * 5)
    conn._send_queue.get_nowait()

    snapshot = traffic._snapshot()
    assert snapshot["self"]["outbound_bytes"] == 5
    assert snapshot["helper"]["outbound_bytes"] == 0


@pytest.mark.asyncio
async def test_failed_send_is_not_counted():
    traffic._reset()

    class _BrokenConnection:
        async def send(self, data):
            raise ConnectionError("closed")

        async def recv(self):
            raise ConnectionError("closed")

    conn = _BrokenConnection()
    assert traffic.instrument_connection(traffic.ROLE_SELF, conn) is True
    with pytest.raises(ConnectionError):
        await conn.send(b"never sent")
    assert traffic._snapshot()["self"]["outbound_bytes"] == 0


@pytest.mark.asyncio
async def test_cdn_client_connections_are_counted_once():
    traffic._reset()
    host = _CdnHost()
    assert traffic.instrument_client(traffic.ROLE_SELF, host) is True

    cdn_client = await host._get_cdn_client(object())
    assert cdn_client is host.cdn_client
    conn = cdn_client._connection("127.0.0.1", 443, 2, loggers=_LOGGERS)
    assert conn._lifeos_traffic_role == traffic.ROLE_SELF

    conn._connected = True
    await conn.send(b"d" * 11)
    conn._send_queue.get_nowait()
    assert traffic._snapshot()["self"]["outbound_bytes"] == 11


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

    assert snapshot is not None
    assert snapshot["interval_s"] == pytest.approx(300.0)
    assert snapshot["outbound_bytes"] == 125
    assert snapshot["inbound_bytes"] == 75
    lines = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith("TELETHON_TRAFFIC")
    ]
    assert len(lines) == 1
    assert "interval_s=300.0" in lines[0]
    assert "self_outbound_bytes=120" in lines[0]
    assert "helper_inbound_bytes=45" in lines[0]

    assert traffic._snapshot()["self"] == {
        "outbound_bytes": 0,
        "inbound_bytes": 0,
    }
    assert traffic._snapshot()["helper"] == {
        "outbound_bytes": 0,
        "inbound_bytes": 0,
    }
    assert traffic.maybe_emit(now=1301.0) is None


@pytest.mark.asyncio
async def test_log_contains_no_payload(caplog):
    traffic._reset()
    conn = _connection()
    traffic.instrument_connection(traffic.ROLE_SELF, conn)
    conn._connected = True
    secret = b"secret-payload-do-not-log-7f31c9"
    await conn.send(secret)

    traffic._last_report_at = 2000.0
    with caplog.at_level(logging.INFO, logger=traffic.__name__):
        traffic.maybe_emit(now=2300.0)

    assert "secret-payload-do-not-log" not in caplog.text
    assert f"outbound_bytes={len(secret)}" in caplog.text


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
