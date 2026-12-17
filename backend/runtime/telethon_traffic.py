"""Byte counters at the existing Telethon stream boundary.

Verified against Telethon 1.43.0, the version pinned in ``requirements.txt``.
``ConnectionTcpFull`` opens an asyncio ``StreamReader``/``StreamWriter`` pair.
Its send loop calls ``Connection._send`` -> ``writer.write(codec.encode_packet(data))``,
and its receive loop calls ``Connection._recv`` -> ``codec.read_packet(reader)``
-> ``reader.readexactly(...)``.

Each existing connection gets its ``_connect`` method wrapped once.  After
Telethon opens (or reopens) the stream, the new writer's ``write`` method and
the new reader's ``readexactly``/``readline`` methods are wrapped once.  The
counters add the encoded frame bytes Telethon hands to and reads from asyncio:
TCPFull length/sequence/CRC32 framing (12 bytes per packet), encrypted
messages, acknowledgements, pings and the pre-auth plain handshake packets.

Excluded: TCP/IP headers, TLS records (when a proxy uses TLS), DNS, kernel
retransmissions, protocol tag or obfuscation-header bytes written inside
``_connect`` before the stream wrapper is installed (TCPFull writes none), and
bytes still buffered in the kernel when a connection closes.  These counters
are not Render's billed NAT egress.

No payload, message content, identifier, session value or credential is read,
copied, stored or logged.  Only integer byte lengths are kept.  One bounded
aggregate line is emitted every five minutes by the existing diagnostics loop;
no new client, listener, scheduler, task or worker is created.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time

logger = logging.getLogger(__name__)

ROLE_SELF = "self"
ROLE_HELPER = "helper"
ROLES = (ROLE_SELF, ROLE_HELPER)

REPORT_INTERVAL_S = 300.0

_CONNECTION_MARKER = "_lifeos_traffic_role"
_CLIENT_MARKER = "_lifeos_traffic_role"
_CLASS_MARKER = "_lifeos_traffic_class_role"
_STREAM_MARKER = "_lifeos_traffic_stream_role"
_CDN_MARKER = "_lifeos_traffic_cdn_role"

_state = {
    role: {"outbound_bytes": 0, "inbound_bytes": 0} for role in ROLES
}
_lock = threading.Lock()
_last_report_at = time.monotonic()
_warned_roles: set[str] = set()


def _add(role: str, direction: str, size: int) -> None:
    try:
        amount = int(size)
        if amount <= 0 or role not in _state:
            return
        if direction != "outbound_bytes" and direction != "inbound_bytes":
            return
        with _lock:
            _state[role][direction] += amount
    except Exception:
        pass


def _warn_client_wrap(role: str) -> None:
    if role not in _warned_roles:
        _warned_roles.add(role)
        logger.warning(
            "TELETHON_TRAFFIC_INSTRUMENT_FAILED role=%s reason=client_wrap",
            role,
        )


def _wrap_writer(role: str, writer) -> bool:
    if writer is None:
        return False
    existing = getattr(writer, _STREAM_MARKER, None)
    if existing is not None:
        return existing == role

    original = getattr(writer, "write", None)
    if not callable(original):
        return False

    def counted_write(data):
        result = original(data)
        try:
            _add(role, "outbound_bytes", len(data))
        except Exception:
            pass
        return result

    try:
        writer.write = counted_write
        setattr(writer, _STREAM_MARKER, role)
    except Exception:
        try:
            writer.write = original
        except Exception:
            pass
        return False
    return True


def _wrap_reader(role: str, reader) -> bool:
    if reader is None:
        return False
    existing = getattr(reader, _STREAM_MARKER, None)
    if existing is not None:
        return existing == role

    replaced = []

    original_readexactly = getattr(reader, "readexactly", None)
    if callable(original_readexactly):
        async def counted_readexactly(n):
            try:
                data = await original_readexactly(n)
            except asyncio.IncompleteReadError as exc:
                try:
                    _add(role, "inbound_bytes", len(exc.partial or b""))
                except Exception:
                    pass
                raise
            try:
                _add(role, "inbound_bytes", len(data))
            except Exception:
                pass
            return data

        try:
            reader.readexactly = counted_readexactly
            replaced.append(("readexactly", original_readexactly))
        except Exception:
            pass

    original_readline = getattr(reader, "readline", None)
    if callable(original_readline):
        async def counted_readline():
            try:
                data = await original_readline()
            except asyncio.IncompleteReadError as exc:
                try:
                    _add(role, "inbound_bytes", len(exc.partial or b""))
                except Exception:
                    pass
                raise
            try:
                _add(role, "inbound_bytes", len(data))
            except Exception:
                pass
            return data

        try:
            reader.readline = counted_readline
            replaced.append(("readline", original_readline))
        except Exception:
            pass

    if not replaced:
        return False

    try:
        setattr(reader, _STREAM_MARKER, role)
    except Exception:
        for name, original in replaced:
            try:
                setattr(reader, name, original)
            except Exception:
                pass
        return False
    return True


def _wrap_streams(role: str, connection) -> None:
    try:
        _wrap_writer(role, getattr(connection, "_writer", None))
        _wrap_reader(role, getattr(connection, "_reader", None))
    except Exception:
        pass


def instrument_connection(role: str, connection) -> bool:
    """Instrument one existing Telethon connection without changing behavior.

    ``_connect`` is wrapped once on the connection object and remains wrapped
    across reconnects.  Each reconnect replaces the reader/writer pair, so the
    wrapper installs fresh counters on the new stream objects before Telethon
    starts its send/receive loops.  A connection and its streams are never
    wrapped for two roles or twice for the same role.
    """
    if role not in _state or connection is None:
        return False
    existing = getattr(connection, _CONNECTION_MARKER, None)
    if existing is not None:
        return existing == role

    original_connect = getattr(connection, "_connect", None)
    if not callable(original_connect):
        return False

    async def counted_connect(*args, **kwargs):
        result = await original_connect(*args, **kwargs)
        _wrap_streams(role, connection)
        return result

    try:
        connection._connect = counted_connect
        setattr(connection, _CONNECTION_MARKER, role)
    except Exception:
        try:
            connection._connect = original_connect
        except Exception:
            pass
        return False

    try:
        if getattr(connection, "_connected", False):
            _wrap_streams(role, connection)
    except Exception:
        pass
    return True


def _connection_class(role: str, base):
    if not isinstance(base, type):
        return None
    existing = getattr(base, _CLASS_MARKER, None)
    if existing is not None:
        return base if existing == role else None

    class CountedConnection(base):  # type: ignore[misc, valid-type]
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            instrument_connection(role, self)

    CountedConnection.__name__ = base.__name__
    CountedConnection.__qualname__ = getattr(base, "__qualname__", base.__name__)
    CountedConnection.__module__ = getattr(base, "__module__", __name__)
    setattr(CountedConnection, _CLASS_MARKER, role)
    return CountedConnection


def instrument_client(role: str, client) -> bool:
    """Instrument every connection this existing client creates.

    The client's existing ``_connection`` class is replaced by a subclass, so
    Telethon still receives a class (``issubclass`` and ``set_proxy`` keep
    working).  This covers the main sender, reconnects, exported media senders
    and the initial CDN connection.  It does not create a client, connection
    or task.
    """
    if role not in _state or client is None:
        return False
    existing = getattr(client, _CLIENT_MARKER, None)
    if existing is not None:
        return existing == role

    factory = getattr(client, "_connection", None)
    if isinstance(factory, type):
        wrapped = _connection_class(role, factory)
        if wrapped is None:
            return False
        target = wrapped
    elif callable(factory):
        def counted_connection(*args, **kwargs):
            connection = factory(*args, **kwargs)
            try:
                instrument_connection(role, connection)
            except Exception:
                pass
            return connection

        target = counted_connection
    else:
        return False

    try:
        client._connection = target
        setattr(client, _CLIENT_MARKER, role)
    except Exception:
        try:
            client._connection = factory
        except Exception:
            pass
        _warn_client_wrap(role)
        return False

    try:
        sender_connection = getattr(getattr(client, "_sender", None), "_connection", None)
        if sender_connection is not None:
            instrument_connection(role, sender_connection)
    except Exception:
        pass

    try:
        _wrap_cdn_factory(role, client)
    except Exception:
        pass
    return True


def _wrap_cdn_factory(role: str, client) -> None:
    """Count connections of the short-lived CDN client Telethon may create.

    The CDN client's first connection uses the parent client's wrapped
    ``_connection`` class already.  This hook instruments the returned CDN
    client so its later reconnects also use a wrapped connection class.
    """
    if getattr(client, _CDN_MARKER, None) is not None:
        return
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
        setattr(client, _CDN_MARKER, role)
    except Exception:
        pass


def _snapshot() -> dict:
    with _lock:
        return {
            "self": dict(_state[ROLE_SELF]),
            "helper": dict(_state[ROLE_HELPER]),
        }


def maybe_emit(now: float | None = None) -> dict | None:
    """Emit one bounded aggregate line when the five-minute interval is due.

    Counters are read and reset under one lock, so no packet can land between
    the snapshot and the reset.  The returned snapshot is for tests; production
    callers ignore it.
    """
    global _last_report_at

    current = time.monotonic() if now is None else float(now)
    with _lock:
        elapsed = current - _last_report_at
        if elapsed < REPORT_INTERVAL_S:
            return None
        snapshot = {
            "self": dict(_state[ROLE_SELF]),
            "helper": dict(_state[ROLE_HELPER]),
        }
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
    with _lock:
        for role in ROLES:
            _state[role]["outbound_bytes"] = 0
            _state[role]["inbound_bytes"] = 0
        _last_report_at = time.monotonic()
    _warned_roles.clear()
