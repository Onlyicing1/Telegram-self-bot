"""Focused tests for NAT/transport egress attribution.

Everything here is offline: the fake connection never opens a socket and the
client factories are replaced with fakes.  No Telegram, Supabase or provider
request is made.
"""
from __future__ import annotations

import asyncio
import logging
import types
from datetime import datetime, timezone

import pytest
from telethon.network.connection.tcpfull import ConnectionTcpFull

from backend.observability import egress_attribution as egress


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    monkeypatch.delenv(egress.ENV_FLAG, raising=False)
    egress.reset()
    yield
    egress.reset()


def _enable(monkeypatch) -> None:
    monkeypatch.setenv(egress.ENV_FLAG, "1")


def _transport(category: str) -> dict:
    return egress.snapshot()["transport"].get(category, {})


class _BaseConnection:
    """A stand-in with the same send/recv contract the wrapper delegates to."""

    def __init__(self, *args, **kwargs) -> None:
        self.sent = []
        self.frames = [b"abc"]
        self.fail_send = False

    async def send(self, data):
        if self.fail_send:
            raise ConnectionError("not connected")
        self.sent.append(data)

    async def recv(self):
        return self.frames.pop(0) if self.frames else b""


# ── opt-in and delegation ───────────────────────────────────────────────────


def test_disabled_returns_the_base_class_unchanged():
    assert egress.enabled() is False
    assert (
        egress.telegram_connection_class(
            _BaseConnection, egress.TELEGRAM_SELF_TRANSPORT
        )
        is _BaseConnection
    )


@pytest.mark.parametrize("value", ["", "0", "true", "yes", " 1", "1 ", "2"])
def test_only_exactly_one_wraps_the_connection(monkeypatch, value):
    monkeypatch.setenv(egress.ENV_FLAG, value)
    assert (
        egress.telegram_connection_class(
            _BaseConnection, egress.TELEGRAM_SELF_TRANSPORT
        )
        is _BaseConnection
    )


def test_unknown_category_is_never_wrapped(monkeypatch):
    _enable(monkeypatch)
    assert (
        egress.telegram_connection_class(_BaseConnection, "not_a_category")
        is _BaseConnection
    )


@pytest.mark.asyncio
async def test_wrapper_counts_outbound_and_inbound_separately(monkeypatch):
    _enable(monkeypatch)
    cls = egress.telegram_connection_class(
        _BaseConnection, egress.TELEGRAM_SELF_TRANSPORT
    )
    assert issubclass(cls, _BaseConnection)

    conn = cls()
    await conn.send(b"12345")
    assert await conn.recv() == b"abc"
    assert await conn.recv() == b""

    snapshot = egress.snapshot()
    bucket = snapshot["transport"][egress.TELEGRAM_SELF_TRANSPORT]
    assert bucket["outbound_bytes"] == 5
    assert bucket["inbound_bytes"] == 3
    assert bucket["send_operations"] == 1
    assert bucket["recv_operations"] == 1
    assert bucket["connections"] == 1
    # Transport bytes are never folded into the payload totals.
    assert snapshot["totals"]["exact_payload_bytes"] == 0
    assert snapshot["totals"]["exact_inbound_bytes"] == 0


@pytest.mark.asyncio
async def test_helper_and_self_stay_in_separate_buckets(monkeypatch):
    _enable(monkeypatch)
    self_cls = egress.telegram_connection_class(
        _BaseConnection, egress.TELEGRAM_SELF_TRANSPORT
    )
    helper_cls = egress.telegram_connection_class(
        _BaseConnection, egress.TELEGRAM_HELPER_TRANSPORT
    )
    await self_cls().send(b"1234567")
    await helper_cls().send(b"123")

    assert _transport(egress.TELEGRAM_SELF_TRANSPORT)["outbound_bytes"] == 7
    assert _transport(egress.TELEGRAM_HELPER_TRANSPORT)["outbound_bytes"] == 3
    assert (
        egress.snapshot()["transport_totals"]["outbound_bytes"] == 10
    )


@pytest.mark.asyncio
async def test_send_failure_propagates_and_counts_nothing(monkeypatch):
    _enable(monkeypatch)
    cls = egress.telegram_connection_class(
        _BaseConnection, egress.TELEGRAM_SELF_TRANSPORT
    )
    conn = cls()
    conn.fail_send = True

    with pytest.raises(ConnectionError):
        await conn.send(b"12345")

    assert _transport(egress.TELEGRAM_SELF_TRANSPORT)["outbound_bytes"] == 0


@pytest.mark.asyncio
async def test_concurrent_sends_are_counted_exactly(monkeypatch):
    _enable(monkeypatch)
    cls = egress.telegram_connection_class(
        _BaseConnection, egress.TELEGRAM_SELF_TRANSPORT
    )
    conn = cls()

    await asyncio.gather(*(conn.send(b"abc") for _ in range(200)))

    bucket = _transport(egress.TELEGRAM_SELF_TRANSPORT)
    assert bucket["outbound_bytes"] == 600
    assert bucket["send_operations"] == 200


@pytest.mark.asyncio
async def test_media_payload_and_transport_are_not_double_counted(monkeypatch):
    _enable(monkeypatch)
    cls = egress.telegram_connection_class(
        _BaseConnection, egress.TELEGRAM_SELF_TRANSPORT
    )
    conn = cls()
    await conn.send(b"0123456789")
    egress.record_exact(egress.TELEGRAM_SELF_UPLOAD, 10, label="deep_save")

    snapshot = egress.snapshot()
    assert snapshot["transport_totals"]["outbound_bytes"] == 10
    # The payload tracker is a labelled subset, kept in its own channel.
    assert snapshot["totals"]["exact_payload_bytes"] == 10
    assert snapshot["transport_totals"]["outbound_bytes"] == 10


def test_download_inbound_is_not_outbound(monkeypatch):
    _enable(monkeypatch)
    egress.record_telegram_download(b"abcd", label="save_download")
    snapshot = egress.snapshot()
    assert snapshot["totals"]["exact_inbound_bytes"] == 4
    assert snapshot["totals"]["exact_payload_bytes"] == 0
    assert snapshot["transport_totals"]["outbound_bytes"] == 0


# ── window, month and reset ────────────────────────────────────────────────


def test_reset_clears_window_and_month(monkeypatch):
    _enable(monkeypatch)
    egress._add_transport(egress.TELEGRAM_SELF_TRANSPORT, "out", 10)
    assert egress.snapshot()["transport_month_totals"]["outbound_bytes"] == 10

    egress.reset()

    snapshot = egress.snapshot()
    assert snapshot["transport"] == {}
    assert snapshot["transport_month"] == {}
    assert snapshot["transport_month_totals"]["outbound_bytes"] == 0


def test_month_rollover_starts_a_new_month_bucket(monkeypatch):
    _enable(monkeypatch)
    egress._add_transport(egress.TELEGRAM_SELF_TRANSPORT, "out", 10)

    egress._roll_month_locked(datetime(1999, 1, 1, tzinfo=timezone.utc))
    egress._add_transport(egress.TELEGRAM_SELF_TRANSPORT, "out", 4)

    snapshot = egress.snapshot()
    assert snapshot["transport_totals"]["outbound_bytes"] == 14
    assert snapshot["transport_month_totals"]["outbound_bytes"] == 4


# ── bounded report ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_report_contains_fixed_fields_and_a_residual(monkeypatch, caplog):
    _enable(monkeypatch)
    caplog.set_level(logging.INFO, logger=egress.__name__)

    self_cls = egress.telegram_connection_class(
        _BaseConnection, egress.TELEGRAM_SELF_TRANSPORT
    )
    helper_cls = egress.telegram_connection_class(
        _BaseConnection, egress.TELEGRAM_HELPER_TRANSPORT
    )
    await self_cls().send(b"12345")
    await helper_cls().send(b"123")

    assert egress.flush(policy={"render_monthly_bytes": 1000}) is True

    text = caplog.text
    assert "[EGRESS_ATTRIBUTION_REPORT]" in text
    assert "method=telethon_transport+http_body" in text
    assert "telegram_self_out_bytes=5" in text
    assert "telegram_helper_out_bytes=3" in text
    assert "render_monthly_bytes=1000" in text
    assert "attributed_month_bytes=8" in text
    assert "residual_bytes=992" in text
    assert "coverage=partial" in text


@pytest.mark.asyncio
async def test_report_never_contains_payload_contents(monkeypatch, caplog):
    _enable(monkeypatch)
    caplog.set_level(logging.INFO, logger=egress.__name__)
    cls = egress.telegram_connection_class(
        _BaseConnection, egress.TELEGRAM_SELF_TRANSPORT
    )
    await cls().send(b"super-secret-token")

    egress.flush(policy={"render_monthly_bytes": 100})

    assert "super-secret-token" not in caplog.text
    assert "telegram_self_out_bytes=18" in caplog.text


@pytest.mark.asyncio
async def test_report_without_render_data_marks_residual_unavailable(
    monkeypatch, caplog
):
    _enable(monkeypatch)
    caplog.set_level(logging.INFO, logger=egress.__name__)
    cls = egress.telegram_connection_class(
        _BaseConnection, egress.TELEGRAM_SELF_TRANSPORT
    )
    await cls().send(b"abc")

    assert egress.flush() is True
    assert "render_monthly_bytes=-" in caplog.text
    assert "residual_bytes=-" in caplog.text


# ── client wiring ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_self_client_is_built_with_the_attributed_connection(monkeypatch):
    _enable(monkeypatch)
    import backend.bot.client as bot_client

    captured = {}

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)

        async def connect(self):
            return None

        async def is_user_authorized(self):
            return True

        async def get_me(self):
            return types.SimpleNamespace(first_name="owner", id=1)

    monkeypatch.setattr(bot_client, "TelegramClient", _FakeClient)
    monkeypatch.setattr(bot_client, "StringSession", lambda value: value)

    await bot_client.build_client(1, "hash", "session")

    connection = captured["connection"]
    assert issubclass(connection, ConnectionTcpFull)
    assert connection._egress_attributed is True


@pytest.mark.asyncio
async def test_helper_client_is_built_with_the_attributed_connection(monkeypatch):
    _enable(monkeypatch)
    import backend.helper.client as helper_client

    captured = {}

    class _FakeClient:
        def __init__(self, *args, **kwargs):
            captured.update(kwargs)

        async def connect(self):
            return None

        async def start(self, **kwargs):
            return None

        async def get_me(self):
            return types.SimpleNamespace(username="helper", id=2)

        async def disconnect(self):
            return None

    monkeypatch.setattr(helper_client, "TelegramClient", _FakeClient)
    monkeypatch.setattr(helper_client, "StringSession", lambda: "session")

    try:
        await helper_client.build_helper("token")
    finally:
        await helper_client.disconnect_helper()

    connection = captured["connection"]
    assert issubclass(connection, ConnectionTcpFull)
    assert connection._egress_attributed is True
