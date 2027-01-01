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

Channel-difference diagnostics (Telethon 1.43.0):
``_instrument_message_box`` replaces a client's ``_message_box`` with a
read-only pass-through proxy only when the verified 1.43.0 attributes exist
(``map``, ``getting_diff_for``, ``possible_gaps`` and the update methods).
Trigger attribution compares the internal state before and after Telethon's
own calls without changing any argument, return value, exception or timeout:

* ``check_deadlines``: a newly added channel entry that was in
  ``possible_gaps`` before the call is ``pts_gap``; another newly added channel
  entry is ``inactivity`` (the 15-minute no-update deadline).
* ``process_updates`` / ``apply_difference`` / ``apply_channel_difference``:
  a newly added channel entry is ``update_channel_too_long`` (in Telethon
  1.43.0 ``UpdateChannelTooLong`` is the only path that adds a channel entry
  there).
* Any channel request without a recorded reason, or a changed internal
  structure, is ``other`` and never breaks the update loop.

Request counts happen when Telethon builds a channel-difference request;
``sent_get_channel_difference`` counts actual successful sender batches that
contained ``GetChannelDifferenceRequest`` at the existing RPC boundary.  The
existing ``updates_sync`` and ``protocol_ack`` categories are unchanged and
no request is added to them twice.  Responses are classified by the returned
constructor name (``ChannelDifferenceEmpty``, ``ChannelDifference``,
``ChannelDifferenceTooLong``) and bounded item-count buckets.  The aggregate
number of tracked channel states is sampled from ``MessageBox.map`` at report
time.  An ephemeral in-memory reason map is kept only while a difference is in
flight, is bounded, is never logged or persisted, and is cleared when the entry
ends.  Only aggregate counts are emitted; no channel id, chat id, user id,
message content, PTS value or session data ever appears in a log field.
"""
from __future__ import annotations

import asyncio
import collections
import logging
import threading
import time
import weakref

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
_RPC_SENDER_MARKER = "_lifeos_rpc_sender_role"
_RPC_SEND_MARKER = "_lifeos_rpc_send_role"
_RPC_EXPORTED_MARKER = "_lifeos_rpc_exported_role"
_MESSAGE_BOX_MARKER = "_lifeos_channel_diff_role"
_PENDING_BATCH_ATTR = "_lifeos_rpc_pending_batches"
_MAX_PENDING_BATCHES = 8
_RPC_METHODS_KEY = "__rpc_methods__"
_TRACKED_RPC_METHODS = frozenset({"GetChannelDifferenceRequest"})

CHANNEL_DIFF_TRIGGERS = (
    "inactivity",
    "pts_gap",
    "update_channel_too_long",
    "other",
)
CHANNEL_DIFF_RESPONSE_SIZE_BUCKETS = (
    "size_0",
    "size_1",
    "size_2_5",
    "size_6_20",
    "size_21_100",
    "size_101_plus",
)
_MAX_TRACKED_DIFF_REASONS = 4096

#: Fixed category vocabulary for outbound MTProto request attribution.
RPC_CATEGORIES = (
    "upload",
    "download",
    "message_send",
    "message_edit",
    "history",
    "updates_sync",
    "protocol_ack",
    "keepalive",
    "auth_session",
    "other",
)
_RPC_METHOD_CATEGORY = {
    "SaveFilePartRequest": "upload",
    "SaveBigFilePartRequest": "upload",
    "GetFileRequest": "download",
    "GetCdnFileRequest": "download",
    "ReuploadCdnFileRequest": "download",
    "SendMessageRequest": "message_send",
    "SendMediaRequest": "message_send",
    "SendMultiMediaRequest": "message_send",
    "ForwardMessagesRequest": "message_send",
    "SendInlineBotResultRequest": "message_send",
    "EditMessageRequest": "message_edit",
    "EditInlineBotMessageRequest": "message_edit",
    "GetHistoryRequest": "history",
    "SearchRequest": "history",
    "GetMessagesRequest": "history",
    "GetDialogsRequest": "history",
    "GetStateRequest": "updates_sync",
    "GetDifferenceRequest": "updates_sync",
    "GetChannelDifferenceRequest": "updates_sync",
    "MsgsAck": "protocol_ack",
    "MsgsStateReq": "protocol_ack",
    "MsgsStateInfo": "protocol_ack",
    "MsgResendReq": "protocol_ack",
    "MsgsAllInfo": "protocol_ack",
    "PingRequest": "keepalive",
    "PingDelayDisconnectRequest": "keepalive",
    "Pong": "keepalive",
    "InvokeWithLayerRequest": "auth_session",
    "InvokeWithoutUpdatesRequest": "auth_session",
    "InitConnectionRequest": "auth_session",
    "GetConfigRequest": "auth_session",
    "ExportAuthorizationRequest": "auth_session",
    "ImportAuthorizationRequest": "auth_session",
    "SendCodeRequest": "auth_session",
    "SignInRequest": "auth_session",
}

_state = {
    role: {"outbound_bytes": 0, "inbound_bytes": 0} for role in ROLES
}


def _blank_rpc_category() -> dict:
    return {
        "operations": 0,
        "plaintext_bytes": 0,
        "exact_payload_bytes": 0,
        "estimated_payload_bytes": 0,
    }


def _blank_rpc_role() -> dict:
    return {
        "total_payload_bytes": 0,
        "total_packets": 0,
        "unclassified_payload_bytes": 0,
        "mixed_batches": 0,
        "mixed_payload_bytes": 0,
        "categories": {category: _blank_rpc_category() for category in RPC_CATEGORIES},
    }


def _blank_channel_diff_role() -> dict:
    return {
        "triggers": {key: 0 for key in CHANNEL_DIFF_TRIGGERS},
        "requests_built": 0,
        "requests_sent": 0,
        "responses": {
            "empty": 0,
            "non_empty": 0,
            "too_long": 0,
            "other": 0,
        },
        "sizes": {
            key: 0 for key in CHANNEL_DIFF_RESPONSE_SIZE_BUCKETS
        },
        "instrument_errors": 0,
    }


def _copy_channel_diff_role(info: dict) -> dict:
    return {
        "triggers": dict(info.get("triggers") or {}),
        "requests_built": int(info.get("requests_built", 0) or 0),
        "requests_sent": int(info.get("requests_sent", 0) or 0),
        "responses": dict(info.get("responses") or {}),
        "sizes": dict(info.get("sizes") or {}),
        "instrument_errors": int(info.get("instrument_errors", 0) or 0),
    }


_rpc_state = {role: _blank_rpc_role() for role in ROLES}
_channel_diff_state = {role: _blank_channel_diff_role() for role in ROLES}
_message_boxes = {role: [] for role in ROLES}
_lock = threading.Lock()
_last_report_at = time.monotonic()
_warned_roles: set[str] = set()
_warned_channel_diff: set[tuple[str, str]] = set()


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


def _rpc_category(request) -> str:
    try:
        name = type(request).__name__
    except Exception:
        return "other"
    return _RPC_METHOD_CATEGORY.get(name, "other")


def _is_channel_entry(entry) -> bool:
    return isinstance(entry, int) and not isinstance(entry, bool)


def _warn_channel_diff_instrument(role: str, reason: str) -> None:
    key = (role, reason)
    if key in _warned_channel_diff:
        return
    _warned_channel_diff.add(key)
    logger.warning(
        "TELETHON_CHANNEL_DIFF_INSTRUMENT_FAILED role=%s reason=%s",
        role,
        reason,
    )


def _bump_channel_diff(
    role: str,
    section: str,
    key: str,
    amount: int = 1,
) -> None:
    try:
        if role not in _channel_diff_state:
            return
        value = int(amount)
        if value <= 0:
            return
        if section == "triggers" and key not in CHANNEL_DIFF_TRIGGERS:
            key = "other"
        if section == "responses" and key not in ("empty", "non_empty", "too_long", "other"):
            key = "other"
        if section == "sizes" and key not in CHANNEL_DIFF_RESPONSE_SIZE_BUCKETS:
            return
        with _lock:
            info = _channel_diff_state[role]
            if section:
                bucket = info.get(section)
                if not isinstance(bucket, dict):
                    return
                bucket[key] = int(bucket.get(key, 0)) + value
            else:
                info[key] = int(info.get(key, 0)) + value
    except Exception:
        pass


def _channel_diff_instrument_error(role: str, reason: str) -> None:
    _bump_channel_diff(role, "", "instrument_errors", 1)
    _warn_channel_diff_instrument(role, reason)


def _channel_diff_size_bucket(total: int) -> str:
    if total <= 0:
        return "size_0"
    if total == 1:
        return "size_1"
    if total <= 5:
        return "size_2_5"
    if total <= 20:
        return "size_6_20"
    if total <= 100:
        return "size_21_100"
    return "size_101_plus"


def _remember_batch(sender, batch) -> None:
    """Attach one outbound batch's request categories to its connection."""
    try:
        if not batch:
            return
        entries = batch if isinstance(batch, (list, tuple)) else [batch]
        per_category: dict[str, list[int]] = {}
        method_counts: dict[str, int] = {}
        for entry in entries:
            states = entry if isinstance(entry, (list, tuple)) else [entry]
            for state in states:
                request = getattr(state, "request", state)
                category = _rpc_category(request)
                try:
                    method_name = type(request).__name__
                except Exception:
                    method_name = ""
                if method_name in _TRACKED_RPC_METHODS:
                    method_counts[method_name] = method_counts.get(method_name, 0) + 1
                try:
                    plaintext = len(getattr(state, "data", b"") or b"")
                except Exception:
                    plaintext = 0
                bucket = per_category.setdefault(category, [0, 0])
                bucket[0] += 1
                bucket[1] += plaintext
        if not per_category:
            return
        connection = getattr(sender, "_connection", None)
        if connection is None:
            return
        pending = getattr(connection, _PENDING_BATCH_ATTR, None)
        if pending is None:
            pending = collections.deque(maxlen=_MAX_PENDING_BATCHES)
            setattr(connection, _PENDING_BATCH_ATTR, pending)
        record = {
            category: (ops, plain) for category, (ops, plain) in per_category.items()
        }
        if method_counts:
            record[_RPC_METHODS_KEY] = method_counts
        pending.append(record)
    except Exception:
        pass


def _record_sent_payload(role: str, payload_bytes: int, pending) -> None:
    if role not in _rpc_state:
        return
    try:
        amount = max(0, int(payload_bytes))
        with _lock:
            state = _rpc_state[role]
            state["total_payload_bytes"] += amount
            state["total_packets"] += 1
            categories = state["categories"]
            if isinstance(pending, dict) and pending:
                methods = pending.get(_RPC_METHODS_KEY)
                if isinstance(methods, dict):
                    try:
                        sent = int(methods.get("GetChannelDifferenceRequest", 0) or 0)
                    except Exception:
                        sent = 0
                    if sent > 0:
                        _channel_diff_state[role]["requests_sent"] += sent
            if not isinstance(pending, dict) or not pending:
                state["unclassified_payload_bytes"] += amount
                return
            safe_pending: dict[str, tuple[int, int]] = {}
            for category, value in pending.items():
                if category == _RPC_METHODS_KEY:
                    continue
                name = category if category in categories else "other"
                try:
                    ops, plain = int(value[0]), int(value[1])
                except Exception:
                    ops, plain = 0, 0
                current = safe_pending.get(name, (0, 0))
                safe_pending[name] = (current[0] + max(0, ops), current[1] + max(0, plain))
            if not safe_pending:
                state["unclassified_payload_bytes"] += amount
                return
            for category, (ops, plain) in safe_pending.items():
                bucket = categories[category]
                bucket["operations"] += ops
                bucket["plaintext_bytes"] += plain
            if len(safe_pending) == 1:
                category = next(iter(safe_pending))
                categories[category]["exact_payload_bytes"] += amount
                return
            state["mixed_batches"] += 1
            state["mixed_payload_bytes"] += amount
            ordered = [category for category in RPC_CATEGORIES if category in safe_pending]
            total_plain = sum(safe_pending[category][1] for category in ordered)
            allocated = 0
            for index, category in enumerate(ordered):
                if index == len(ordered) - 1:
                    share = amount - allocated
                elif total_plain > 0:
                    share = amount * safe_pending[category][1] // total_plain
                else:
                    share = amount // len(ordered)
                allocated += share
                categories[category]["estimated_payload_bytes"] += share
    except Exception:
        pass


class _MessageBoxProxy:
    """Pass-through observer around one Telethon 1.43.0 MessageBox.

    Every method delegates to the original object and returns or raises exactly
    what the original did.  Classification reads only aggregate state (set
    membership, constructor names and item counts); the ephemeral reason map is
    used only to attribute the next request and is never logged or persisted.
    """

    def __init__(self, role: str, inner):
        object.__setattr__(self, "_role", role)
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_reasons", {})

    def __getattr__(self, name):
        inner = object.__getattribute__(self, "_inner")
        return getattr(inner, name)

    def _fail(self, reason: str) -> None:
        _channel_diff_instrument_error(self._role, reason)

    def _getting_snapshot(self):
        try:
            return set(self._inner.getting_diff_for)
        except Exception:
            self._fail("trigger_state")
            return None

    def _prune_reasons(self) -> None:
        try:
            active = {
                entry
                for entry in self._inner.getting_diff_for
                if _is_channel_entry(entry)
            }
        except Exception:
            self._fail("reason_prune")
            return
        reasons = self._reasons
        for entry in list(reasons):
            if entry not in active:
                reasons.pop(entry, None)

    def _remember_new_channels(self, before, reason: str) -> None:
        if before is None:
            return
        try:
            current = set(self._inner.getting_diff_for)
        except Exception:
            self._fail("trigger_state")
            return
        reasons = self._reasons
        for entry in current - before:
            if not _is_channel_entry(entry):
                continue
            if len(reasons) >= _MAX_TRACKED_DIFF_REASONS and entry not in reasons:
                reasons.pop(next(iter(reasons)), None)
            reasons[entry] = reason

    def _call_observing_new_triggers(self, reason: str, method, *args, **kwargs):
        before = self._getting_snapshot()
        try:
            result = method(*args, **kwargs)
        finally:
            try:
                self._remember_new_channels(before, reason)
            except Exception:
                self._fail("trigger_classify")
        return result

    def check_deadlines(self):
        inner = self._inner
        before_getting = None
        before_gaps: set = set()
        try:
            before_getting = set(inner.getting_diff_for)
            before_gaps = set(inner.possible_gaps.keys())
        except Exception:
            self._fail("deadline_state")
        result = inner.check_deadlines()
        if before_getting is not None:
            try:
                current = set(inner.getting_diff_for)
                reasons = self._reasons
                for entry in current - before_getting:
                    if not _is_channel_entry(entry):
                        continue
                    reason = "pts_gap" if entry in before_gaps else "inactivity"
                    if len(reasons) >= _MAX_TRACKED_DIFF_REASONS and entry not in reasons:
                        reasons.pop(next(iter(reasons)), None)
                    reasons[entry] = reason
                self._prune_reasons()
            except Exception:
                self._fail("deadline_classify")
        return result

    def process_updates(self, *args, **kwargs):
        return self._call_observing_new_triggers(
            "update_channel_too_long",
            self._inner.process_updates,
            *args,
            **kwargs,
        )

    def apply_difference(self, *args, **kwargs):
        return self._call_observing_new_triggers(
            "update_channel_too_long",
            self._inner.apply_difference,
            *args,
            **kwargs,
        )

    def get_channel_difference(self, *args, **kwargs):
        result = self._inner.get_channel_difference(*args, **kwargs)
        try:
            if result is None:
                self._prune_reasons()
            else:
                reason = "other"
                try:
                    entry = result.channel.channel_id
                    reason = self._reasons.get(entry, "other")
                    if reason not in CHANNEL_DIFF_TRIGGERS:
                        reason = "other"
                except Exception:
                    self._fail("request_entry")
                _bump_channel_diff(self._role, "triggers", reason, 1)
                _bump_channel_diff(self._role, "", "requests_built", 1)
        except Exception:
            self._fail("request_count")
        return result

    def _classify_response_size(self, diff, fields) -> None:
        total = 0
        for field in fields:
            value = getattr(diff, field, None)
            if value:
                total += len(value)
        _bump_channel_diff(
            self._role,
            "sizes",
            _channel_diff_size_bucket(total),
            1,
        )

    def _classify_response(self, diff) -> None:
        try:
            name = type(diff).__name__
            if name == "ChannelDifferenceEmpty":
                _bump_channel_diff(self._role, "responses", "empty", 1)
            elif name == "ChannelDifference":
                _bump_channel_diff(self._role, "responses", "non_empty", 1)
                self._classify_response_size(
                    diff,
                    ("new_messages", "other_updates", "chats", "users"),
                )
            elif name == "ChannelDifferenceTooLong":
                _bump_channel_diff(self._role, "responses", "non_empty", 1)
                _bump_channel_diff(self._role, "responses", "too_long", 1)
                self._classify_response_size(diff, ("messages", "chats", "users"))
            else:
                _bump_channel_diff(self._role, "responses", "other", 1)
        except Exception:
            self._fail("response_classify")

    def apply_channel_difference(self, request, diff, chat_hashes):
        before = self._getting_snapshot()
        try:
            result = self._inner.apply_channel_difference(request, diff, chat_hashes)
        finally:
            try:
                self._remember_new_channels(before, "update_channel_too_long")
                self._prune_reasons()
            except Exception:
                self._fail("apply_classify")
        self._classify_response(diff)
        return result

    def end_channel_difference(self, *args, **kwargs):
        result = self._inner.end_channel_difference(*args, **kwargs)
        try:
            self._prune_reasons()
        except Exception:
            self._fail("end_classify")
        return result

    def tracked_channel_count(self):
        try:
            mapping = self._inner.map
            return sum(1 for key in mapping if _is_channel_entry(key))
        except Exception:
            self._fail("tracked_state")
            return None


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


def _wrap_send(role: str, connection) -> bool:
    """Attribute each successful connection payload to its queued RPC batch."""
    if connection is None:
        return False
    existing = getattr(connection, _RPC_SEND_MARKER, None)
    if existing is not None:
        return existing == role
    original = getattr(connection, "send", None)
    if not callable(original):
        return False

    async def counted_send(data):
        try:
            size = len(data)
        except Exception:
            size = 0
        pending = None
        try:
            queue = getattr(connection, _PENDING_BATCH_ATTR, None)
            if queue:
                pending = queue.popleft()
        except Exception:
            pending = None
        result = await original(data)
        try:
            _record_sent_payload(role, size, pending)
        except Exception:
            pass
        return result

    try:
        connection.send = counted_send
        setattr(connection, _RPC_SEND_MARKER, role)
    except Exception:
        try:
            connection.send = original
        except Exception:
            pass
        return False
    return True


def _instrument_sender(role: str, sender) -> bool:
    """Wrap the existing sender's packer queue getter to label batches."""
    if sender is None:
        return False
    existing = getattr(sender, _RPC_SENDER_MARKER, None)
    if existing is not None:
        return existing == role
    queue = getattr(sender, "_send_queue", None)
    getter = getattr(queue, "get", None)
    if not callable(getter):
        return False

    async def counted_get(*args, **kwargs):
        result = await getter(*args, **kwargs)
        try:
            if isinstance(result, (tuple, list)) and len(result) == 2 and result[0]:
                _remember_batch(sender, result[0])
        except Exception:
            pass
        return result

    try:
        queue.get = counted_get
        setattr(sender, _RPC_SENDER_MARKER, role)
    except Exception:
        try:
            queue.get = getter
        except Exception:
            pass
        return False
    return True


def _wrap_exported_sender_factory(role: str, client) -> None:
    if getattr(client, _RPC_EXPORTED_MARKER, None) is not None:
        return
    factory = getattr(client, "_create_exported_sender", None)
    if not callable(factory):
        return

    async def counted_create(*args, **kwargs):
        sender = await factory(*args, **kwargs)
        try:
            _instrument_sender(role, sender)
        except Exception:
            pass
        return sender

    try:
        client._create_exported_sender = counted_create
        setattr(client, _RPC_EXPORTED_MARKER, role)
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
        _wrap_send(role, connection)
    except Exception:
        pass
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

    sender = getattr(client, "_sender", None)
    try:
        _instrument_sender(role, sender)
    except Exception:
        pass
    try:
        sender_connection = getattr(sender, "_connection", None)
        if sender_connection is not None:
            instrument_connection(role, sender_connection)
    except Exception:
        pass

    try:
        _wrap_cdn_factory(role, client)
    except Exception:
        pass
    try:
        _wrap_exported_sender_factory(role, client)
    except Exception:
        pass
    try:
        _instrument_message_box(role, client)
    except Exception:
        pass
    return True


_MESSAGE_BOX_METHODS = (
    "check_deadlines",
    "get_channel_difference",
    "process_updates",
    "apply_channel_difference",
    "end_channel_difference",
    "apply_difference",
)


def _message_box_supported(inner) -> bool:
    if inner is None:
        return False
    for attr in ("map", "getting_diff_for", "possible_gaps"):
        try:
            getattr(inner, attr)
        except Exception:
            return False
    for method in _MESSAGE_BOX_METHODS:
        try:
            if not callable(getattr(inner, method, None)):
                return False
        except Exception:
            return False
    return True


def _instrument_message_box(role: str, client) -> bool:
    """Observe one existing Telethon client's MessageBox without changing it.

    Telethon 1.43.0 has no update-hook for channel-difference triggers, so the
    client's existing ``_message_box`` object is replaced by a read-only
    pass-through proxy.  If the verified attributes are missing or the object
    cannot be replaced, instrumentation is skipped and the original client is
    left exactly as it was.
    """
    if role not in _state or client is None:
        return False
    try:
        existing = getattr(client, _MESSAGE_BOX_MARKER, None)
    except Exception:
        existing = None
    if existing is not None:
        return existing == role
    try:
        if not hasattr(client, "_message_box"):
            return False
        inner = getattr(client, "_message_box", None)
    except Exception:
        return False
    if isinstance(inner, _MessageBoxProxy):
        try:
            setattr(client, _MESSAGE_BOX_MARKER, inner._role)
        except Exception:
            pass
        return inner._role == role
    if not _message_box_supported(inner):
        _warn_channel_diff_instrument(role, "message_box_unsupported")
        return False
    proxy = _MessageBoxProxy(role, inner)
    try:
        client._message_box = proxy
        setattr(client, _MESSAGE_BOX_MARKER, role)
    except Exception:
        try:
            client._message_box = inner
        except Exception:
            pass
        _warn_channel_diff_instrument(role, "message_box_wrap")
        return False
    try:
        with _lock:
            _message_boxes[role].append(weakref.ref(proxy))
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


def _rpc_snapshot() -> dict:
    with _lock:
        out = {}
        for role in ROLES:
            info = _rpc_state[role]
            out[role] = {
                "total_payload_bytes": info["total_payload_bytes"],
                "total_packets": info["total_packets"],
                "unclassified_payload_bytes": info["unclassified_payload_bytes"],
                "mixed_batches": info["mixed_batches"],
                "mixed_payload_bytes": info["mixed_payload_bytes"],
                "categories": {
                    category: dict(bucket)
                    for category, bucket in info["categories"].items()
                },
            }
        return out


def _log_rpc_attribution(interval_s: float, snapshot: dict) -> None:
    for role in ROLES:
        info = snapshot.get(role) or {}
        categories = info.get("categories") or {}
        if not info.get("total_packets") and not any(
            bucket.get("operations") for bucket in categories.values()
        ):
            continue
        exact = sum(bucket.get("exact_payload_bytes", 0) for bucket in categories.values())
        estimated = sum(
            bucket.get("estimated_payload_bytes", 0) for bucket in categories.values()
        )
        parts = []
        for category in RPC_CATEGORIES:
            bucket = categories.get(category) or {}
            if not any(bucket.values()):
                continue
            parts.append(
                f"{category}:ops={bucket.get('operations', 0)},"
                f"plaintext_bytes={bucket.get('plaintext_bytes', 0)},"
                f"exact_payload_bytes={bucket.get('exact_payload_bytes', 0)},"
                f"estimated_payload_bytes={bucket.get('estimated_payload_bytes', 0)}"
            )
        logger.info(
            "TELETHON_RPC_ATTRIBUTION interval_s=%.1f role=%s "
            "total_payload_bytes=%d total_packets=%d exact_payload_bytes=%d "
            "estimated_payload_bytes=%d mixed_batches=%d mixed_payload_bytes=%d "
            "unclassified_payload_bytes=%d categories=%s "
            "note=encrypted_mtproto_payload_excludes_tcpfull_framing_tls_tcpip",
            interval_s,
            role,
            info.get("total_payload_bytes", 0),
            info.get("total_packets", 0),
            exact,
            estimated,
            info.get("mixed_batches", 0),
            info.get("mixed_payload_bytes", 0),
            info.get("unclassified_payload_bytes", 0),
            ";".join(parts) if parts else "-",
        )


def _channel_diff_snapshot() -> dict:
    with _lock:
        return {
            role: _copy_channel_diff_role(_channel_diff_state[role])
            for role in ROLES
        }


def _channel_diff_has_activity(info: dict) -> bool:
    if info.get("requests_built") or info.get("requests_sent"):
        return True
    if info.get("instrument_errors"):
        return True
    if any((info.get("triggers") or {}).values()):
        return True
    if any((info.get("responses") or {}).values()):
        return True
    return any((info.get("sizes") or {}).values())


def _log_channel_difference(interval_s: float, snapshot: dict) -> None:
    for role in ROLES:
        info = snapshot.get(role) or {}
        tracked = int(info.get("tracked_channels", 0) or 0)
        if not tracked and not _channel_diff_has_activity(info):
            continue
        triggers = info.get("triggers") or {}
        responses = info.get("responses") or {}
        sizes = info.get("sizes") or {}
        logger.info(
            "TELETHON_CHANNEL_DIFF interval_s=%.1f role=%s tracked_channels=%d "
            "requests_built=%d triggers_inactivity=%d triggers_pts_gap=%d "
            "triggers_update_channel_too_long=%d triggers_other=%d "
            "sent_get_channel_difference=%d "
            "responses_empty=%d responses_non_empty=%d responses_too_long=%d "
            "responses_other=%d response_size_0=%d response_size_1=%d "
            "response_size_2_5=%d response_size_6_20=%d "
            "response_size_21_100=%d response_size_101_plus=%d "
            "instrument_errors=%d note=aggregate_counters_no_identifiers",
            interval_s,
            role,
            tracked,
            int(info.get("requests_built", 0) or 0),
            int(triggers.get("inactivity", 0) or 0),
            int(triggers.get("pts_gap", 0) or 0),
            int(triggers.get("update_channel_too_long", 0) or 0),
            int(triggers.get("other", 0) or 0),
            int(info.get("requests_sent", 0) or 0),
            int(responses.get("empty", 0) or 0),
            int(responses.get("non_empty", 0) or 0),
            int(responses.get("too_long", 0) or 0),
            int(responses.get("other", 0) or 0),
            int(sizes.get("size_0", 0) or 0),
            int(sizes.get("size_1", 0) or 0),
            int(sizes.get("size_2_5", 0) or 0),
            int(sizes.get("size_6_20", 0) or 0),
            int(sizes.get("size_21_100", 0) or 0),
            int(sizes.get("size_101_plus", 0) or 0),
            int(info.get("instrument_errors", 0) or 0),
        )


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
        rpc_snapshot = {}
        channel_diff_snapshot = {}
        box_refs = {}
        for role in ROLES:
            _state[role]["outbound_bytes"] = 0
            _state[role]["inbound_bytes"] = 0
            info = _rpc_state[role]
            rpc_snapshot[role] = {
                "total_payload_bytes": info["total_payload_bytes"],
                "total_packets": info["total_packets"],
                "unclassified_payload_bytes": info["unclassified_payload_bytes"],
                "mixed_batches": info["mixed_batches"],
                "mixed_payload_bytes": info["mixed_payload_bytes"],
                "categories": {
                    category: dict(bucket)
                    for category, bucket in info["categories"].items()
                },
            }
            channel_diff_snapshot[role] = _copy_channel_diff_role(
                _channel_diff_state[role]
            )
            alive = [ref for ref in _message_boxes[role] if ref() is not None]
            _message_boxes[role] = alive
            box_refs[role] = list(alive)
            _rpc_state[role] = _blank_rpc_role()
            _channel_diff_state[role] = _blank_channel_diff_role()
        _last_report_at = current

    tracked = {role: 0 for role in ROLES}
    for role in ROLES:
        for ref in box_refs.get(role, ()):
            proxy = ref()
            if proxy is None:
                continue
            count = proxy.tracked_channel_count()
            if isinstance(count, int) and count > 0:
                tracked[role] += count
    for role in ROLES:
        channel_diff_snapshot[role]["tracked_channels"] = tracked.get(role, 0)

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
    snapshot["rpc"] = rpc_snapshot
    _log_rpc_attribution(elapsed, rpc_snapshot)
    snapshot["channel_difference"] = channel_diff_snapshot
    _log_channel_difference(elapsed, channel_diff_snapshot)
    return snapshot


def _reset() -> None:
    """Test helper: clear counters and restart the reporting interval."""
    global _last_report_at
    with _lock:
        for role in ROLES:
            _state[role]["outbound_bytes"] = 0
            _state[role]["inbound_bytes"] = 0
            _rpc_state[role] = _blank_rpc_role()
            _channel_diff_state[role] = _blank_channel_diff_role()
            _message_boxes[role] = []
        _last_report_at = time.monotonic()
    _warned_roles.clear()
    _warned_channel_diff.clear()
