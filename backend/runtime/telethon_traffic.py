"""Byte counters at the existing Telethon transport boundary.

Telethon 1.43.0 moves every MTProto frame through ``Connection.send`` and
``Connection.recv`` (``MTProtoSender._send_loop`` / ``_recv_loop``, and
``MTProtoPlainSender`` for the pre-auth key handshake).  Each existing client's
connection factory is wrapped so every connection that client creates is
instrumented before it connects: the main sender, the exported senders used for
media transfers, and the initial CDN connection.

The counters add the payload bytes the transport accepts and returns.  They
include the plain-text auth handshake, encrypted messages, acknowledgements and
pings.  They exclude the TCPFull 12-byte frame (length, sequence, CRC32), the
transport tag (none for TCPFull), TLS/TCP/IP headers, and all non-Telegram HTTP.

No payload, identifier, session value or credential is read or logged.  The
only output is one aggregate line every five minutes, emitted by the existing
runtime diagnostics loop.
"""
from __future__ import annotations

import logging
import time

logger = logging.getLogger(__name__)

ROLE_SELF = "self"
ROLE_HELPER = "helper"
ROLES = (ROLE_SELF, ROLE_HELPER)

REPORT_INTERVAL_S = 300.0

_CONNECTION_MARKER = "_lifeos_traffic_role"
_CLIENT_MARKER = "_lifeos_traffic_role"

_state = {
    role: {"outbound_bytes": 0, "inbound_bytes": 0} for role in ROLES
}
_last_report_at = time.monotonic()
_warned_roles: set[str] = set()


def _add(role: str, direction: str, size: int) -> None:
    # This is called from the event loop only; no lock is needed and nothing
    # here may ever raise into the transport.
    try:
        _state[role][direction] += int(size)
    except Exception:
        pass


def instrument_connection(role: str, connection) -> bool:
    """Count bytes on one existing Telethon connection.

    The wrapper is installed once per connection object.  It survives codec
    replacement, so an automatic reconnect on the same object stays counted,
    and it never wraps an already-instrumented connection again.
    """
    if role not in _state or connection is None:
        return False
    if getattr(connection, _CONNECTION_MARKER, None) is not None:
        return getattr(connection, _CONNECTION_MARKER) == role

    send = getattr(connection, "send", None)
    recv = getattr(connection, "recv", None)
    if not callable(send) or not callable(recv):
        return False

    async def counted_send(data):
        await send(data)
        try:
            _add(role, "outbound_bytes", len(data))
        except Exception:
            pass

    async def counted_recv():
        body = await recv()
        try:
            _add(role, "inbound_bytes", len(body))
        except Exception:
            pass
        return body

    try:
        connection.send = counted_send
        connection.recv = counted_recv
        setattr(connection, _CONNECTION_MARKER, role)
    except Exception:
        try:
            connection.send = send
            connection.recv = recv
        except Exception:
            pass
        return False
    return True


def instrument_client(role: str, client) -> bool:
    """Instrument every connection this existing client creates.

    Wrapping the client's connection factory covers the main sender, exported
    senders created by Telethon for media transfers, and the initial CDN
    connection.  It does not create a client, a connection or a task.
    """
    if role not in _state or client is None:
        return False
    if getattr(client, _CLIENT_MARKER, None) == role:
        return True
    if getattr(client, _CLIENT_MARKER, None) is not None:
        return False

    factory = getattr(client, "_connection", None)
    if not callable(factory):
        return False

    def counted_connection(*args, **kwargs):
        connection = factory(*args, **kwargs)
        try:
            instrument_connection(role, connection)
        except Exception:
            pass
        return connection

    try:
        client._connection = counted_connection
        setattr(client, _CLIENT_MARKER, role)
    except Exception:
        if role not in _warned_roles:
            _warned_roles.add(role)
            logger.warning(
                "TELETHON_TRAFFIC_INSTRUMENT_FAILED role=%s reason=client_wrap",
                role,
            )
        return False
    try:
        _wrap_cdn_factory(role, client)
    except Exception:
        pass
    return True


def _wrap_cdn_factory(role: str, client) -> None:
    """Count connections of the short-lived CDN client Telethon may create.

    The CDN client's first connection is already built by the parent client's
    wrapped factory; instrumenting the returned client covers its later
    reconnects and exported senders.  This hook is optional and never raises.
    """
    factory = getattr(client, "_get_cdn_client", None)
    if not callable(factory):
        return

    async def counted_cdn_client(*args, **kwargs):
        cdn_client = await factory(*args, **kwargs)
        try:
            instrument_client(role, cdn_client)
        except Exception:
            pass
        return cdn_client

    try:
        client._get_cdn_client = counted_cdn_client
    except Exception:
        pass


def _snapshot() -> dict:
    return {
        "self": dict(_state[ROLE_SELF]),
        "helper": dict(_state[ROLE_HELPER]),
    }


def maybe_emit(now: float | None = None) -> dict | None:
    """Emit one bounded aggregate line when the five-minute interval is due.

    Counters are read and reset in one synchronous step on the event loop, so
    no packet can land between the snapshot and the reset.  The returned
    snapshot is for tests; production callers ignore it.
    """
    global _last_report_at

    current = time.monotonic() if now is None else float(now)
    elapsed = current - _last_report_at
    if elapsed < REPORT_INTERVAL_S:
        return None

    snapshot = _snapshot()
    for role in ROLES:
        _state[role]["outbound_bytes"] = 0
        _state[role]["inbound_bytes"] = 0
    _last_report_at = current

    outbound = sum(snapshot[role]["outbound_bytes"] for role in ROLES)
    inbound = sum(snapshot[role]["inbound_bytes"] for role in ROLES)
    snapshot["interval_s"] = elapsed
    snapshot["outbound_bytes"] = outbound
    snapshot["inbound_bytes"] = inbound

    logger.info(
        "TELETHON_TRAFFIC interval_s=%.1f outbound_bytes=%d inbound_bytes=%d "
        "total_bytes=%d self_outbound_bytes=%d self_inbound_bytes=%d "
        "helper_outbound_bytes=%d helper_inbound_bytes=%d",
        elapsed,
        outbound,
        inbound,
        outbound + inbound,
        snapshot[ROLE_SELF]["outbound_bytes"],
        snapshot[ROLE_SELF]["inbound_bytes"],
        snapshot[ROLE_HELPER]["outbound_bytes"],
        snapshot[ROLE_HELPER]["inbound_bytes"],
    )
    return snapshot


def _reset() -> None:
    """Test helper: clear counters and restart the reporting interval."""
    global _last_report_at
    for role in ROLES:
        _state[role]["outbound_bytes"] = 0
        _state[role]["inbound_bytes"] = 0
    _warned_roles.clear()
    _last_report_at = time.monotonic()
