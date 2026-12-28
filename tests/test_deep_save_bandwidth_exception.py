"""Deep Save to Saved Messages: narrow staged-policy exception, retained limits.

Policy-focused tests and end-to-end save-pipeline tests (offline fakes).
"""
from __future__ import annotations

import inspect
import os

import pytest
from telethon.tl.types import (
    DocumentAttributeFilename,
    InputFile,
    MessageMediaDocument,
)

from datetime import datetime, timezone

from backend.db import client as db_client
from backend.observability import egress_attribution as egress
from backend.services import outbound_bandwidth_service as bw
from backend.services import save_service

UTC = timezone.utc
NOW = datetime.now(UTC)
DAY = NOW.strftime("%Y-%m-%d")
MONTH = NOW.strftime("%Y-%m")

OWNER = 42
CHAT = -1001234567890
MIB = 1024 * 1024


@pytest.fixture
def policy_store(_outbound_bandwidth_test_accounting):
    return _outbound_bandwidth_test_accounting


def _snapshot(effective: int, *, trusted: bool = True, detail: str = ""):
    current = NOW.isoformat()
    return {
        "trusted": trusted,
        "state": "available" if trusted else "unavailable",
        "detail": detail,
        "tier": bw._policy_tier(effective),
        "effective_monthly_bytes": int(effective),
        "render_monthly_bytes": int(effective),
        "governor_monthly_bytes": 0,
        "policy_floor_bytes": 0,
        "monthly_limit_bytes": bw.MONTHLY_TARGET_BYTES,
        "monthly_period": MONTH,
        "latest_data_at": current,
        "checked_at": current,
        "render_available": trusted,
        "render_partial": False,
        "measurement_status": "trusted" if trusted else "unavailable",
        "measurement_detail": detail,
    }


def _install(monkeypatch, effective: int, *, trusted: bool = True):
    monkeypatch.setattr(
        bw, "_policy_snapshot", _snapshot(effective, trusted=trusted)
    )


# ── staged-policy exception and narrow scope ────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize(
    "effective",
    [2_000_000_000, 2_400_000_000, 2_800_000_000, 3_200_000_000, 3_600_000_000],
)
async def test_deep_save_is_not_blocked_by_any_staged_tier(
    monkeypatch, effective,
):
    _install(monkeypatch, effective)

    assert await bw.ensure_action_allowed(bw.ACTION_DEEP_SAVE_SAVED_MESSAGES, 100)

    with bw.deep_save_saved_messages_scope():
        assert (
            await bw.ensure_action_allowed(
                bw.effective_media_action(bw.ACTION_SINGLE_MEDIA), 100
            )
        )
        assert (
            await bw.ensure_action_allowed(
                bw.effective_media_action(bw.ACTION_BULK_MEDIA), 100
            )
        )
        # Automatic media still loses its exemption inside the scope.
        with pytest.raises(bw.OutboundBandwidthPolicyError):
            with bw.automatic_media_scope():
                await bw.ensure_action_allowed(
                    bw.effective_media_action(bw.ACTION_SINGLE_MEDIA), 100
                )


@pytest.mark.asyncio
async def test_deep_save_scope_does_not_exempt_unrelated_actions(monkeypatch):
    _install(monkeypatch, 3_600_000_000)

    with bw.deep_save_saved_messages_scope():
        assert (
            bw.classify_outbound_action("storage_upload")
            == bw.ACTION_STORAGE_UPLOAD
        )
        assert (
            bw.classify_outbound_action("provider_media")
            == bw.ACTION_PROVIDER_MEDIA
        )
        for action in (
            bw.ACTION_STORAGE_UPLOAD,
            bw.ACTION_PROVIDER_MEDIA,
            bw.ACTION_REUPLOAD,
            bw.ACTION_FILE_UPLOAD,
            bw.ACTION_MEDIA_FORWARD,
        ):
            with pytest.raises(bw.OutboundBandwidthPolicyError):
                await bw.ensure_action_allowed(action, 100)
        with pytest.raises(bw.OutboundBandwidthPolicyError):
            await bw.reserve_outbound_bytes("storage_upload", 100)


@pytest.mark.asyncio
async def test_deep_save_at_60_percent_still_allows_bulk_while_normal_bulk_denied(
    monkeypatch,
):
    _install(monkeypatch, 2_400_000_000)

    with pytest.raises(bw.OutboundBandwidthPolicyError):
        await bw.ensure_action_allowed(bw.ACTION_BULK_MEDIA, 1)
    with bw.deep_save_saved_messages_scope():
        assert await bw.ensure_action_allowed(
            bw.effective_media_action(bw.ACTION_BULK_MEDIA), 1
        )


# ── ledger, daily limit, 4 GB hard limit, fail-closed accounting ────────────

@pytest.mark.asyncio
async def test_deep_save_reservation_still_records_ledger_bytes(
    monkeypatch, policy_store,
):
    _install(monkeypatch, 3_600_000_000)
    with bw.deep_save_saved_messages_scope():
        result = await bw.reserve_outbound_bytes("telegram_media", 5000)

    assert result["category"] == "telegram_media"
    assert result["reserved_bytes"] == 5000
    assert result["monthly_used_bytes"] == 5000
    assert policy_store["state"]["monthly"]["bytes"] == 5000


@pytest.mark.asyncio
async def test_reservation_outside_deep_save_scope_is_still_denied_at_90_percent(
    monkeypatch, policy_store,
):
    _install(monkeypatch, 3_600_000_000)

    with pytest.raises(bw.OutboundBandwidthPolicyError):
        await bw.reserve_outbound_bytes("telegram_media", 5000)
    assert policy_store["state"] == {}


@pytest.mark.asyncio
async def test_deep_save_keeps_the_daily_limit(monkeypatch, policy_store):
    _install(monkeypatch, 3_600_000_000)
    policy_store["state"] = bw._build_state(
        DAY, bw.DAILY_LIMIT_BYTES, MONTH, 0
    )

    with pytest.raises(bw.OutboundBandwidthExceededError) as error:
        with bw.deep_save_saved_messages_scope():
            await bw.reserve_outbound_bytes("telegram_media", 1000)

    assert error.value.period == "daily"
    assert bw.DAILY_LIMIT_BYTES == 150_000_000
    assert policy_store["state"]["monthly"]["bytes"] == 0


@pytest.mark.asyncio
async def test_deep_save_keeps_the_4gb_monthly_hard_limit(
    monkeypatch, policy_store,
):
    _install(monkeypatch, 4_000_000_000)

    with pytest.raises(bw.OutboundBandwidthHardLimitError) as error:
        with bw.deep_save_saved_messages_scope():
            await bw.ensure_action_allowed(bw.ACTION_DEEP_SAVE_SAVED_MESSAGES, 1)
    assert error.value.reason_code == bw.REFUSAL_MONTHLY_HARD_LIMIT

    with pytest.raises(bw.OutboundBandwidthHardLimitError):
        with bw.deep_save_saved_messages_scope():
            await bw.reserve_outbound_bytes("telegram_media", 1)
    assert policy_store["state"] == {}


@pytest.mark.asyncio
async def test_deep_save_reservation_that_would_reach_the_hard_limit_is_refused(
    monkeypatch, policy_store,
):
    _install(monkeypatch, 4_000_000_000 - 500)

    with pytest.raises(bw.OutboundBandwidthHardLimitError) as error:
        with bw.deep_save_saved_messages_scope():
            await bw.reserve_outbound_bytes("telegram_media", 1000)

    assert error.value.reason_code == bw.REFUSAL_RESERVATION_WOULD_EXCEED
    assert policy_store["state"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("trusted", [False])
async def test_deep_save_stays_fail_closed_when_measurement_is_untrusted(
    monkeypatch, trusted,
):
    _install(monkeypatch, 0, trusted=trusted)

    with pytest.raises(bw.OutboundBandwidthHardLimitError) as error:
        with bw.deep_save_saved_messages_scope():
            await bw.ensure_action_allowed(bw.ACTION_DEEP_SAVE_SAVED_MESSAGES, 1)

    assert error.value.reason_code in (
        bw.REFUSAL_MEASUREMENT_UNAVAILABLE,
        bw.REFUSAL_MEASUREMENT_UNTRUSTED,
    )


@pytest.mark.asyncio
async def test_deep_save_accounting_failure_still_denies_upload(
    monkeypatch, policy_store,
):
    _install(monkeypatch, 3_600_000_000)
    monkeypatch.setattr(bw.repo, "update_field", lambda field, value: False)

    with pytest.raises(bw.OutboundBandwidthUnavailableError):
        with bw.deep_save_saved_messages_scope():
            await bw.reserve_outbound_bytes("telegram_media", 1000)


# ── end-to-end save pipeline fakes ──────────────────────────────────────────

class _FakeDoc:
    def __init__(self, doc_id: int, *, size: int = 1000):
        self.id = doc_id
        self.mime_type = "application/pdf"
        self.size = size
        self.attributes = [DocumentAttributeFilename(f"file_{doc_id}.pdf")]


class _FakeMessage:
    def __init__(self, msg_id: int, *, grouped_id=None, size: int = 1000):
        self.id = msg_id
        self.chat_id = CHAT
        self.media = MessageMediaDocument(
            document=_FakeDoc(msg_id, size=size), ttl_seconds=None
        )
        self.text = ""
        self.sender_id = 777
        self.grouped_id = grouped_id
        self.reply_to_msg_id = None

    async def get_sender(self):
        return type("S", (), {"first_name": "Test", "last_name": "User"})()


class _Stored:
    def __init__(self, msg_id: int, grouped_id=None):
        self.id = msg_id
        self.chat_id = 1
        self.grouped_id = grouped_id
        self.media = None
        self.text = ""


class _FakeSaveClient:
    def __init__(self, messages):
        self._by_id = {m.id: m for m in messages}
        self._next_id = 700
        self._serial = 0
        self.payload_size = 1000
        self.send_calls: list = []

    async def get_messages(self, chat_id=None, ids=None, **kwargs):
        if isinstance(ids, (list, tuple)):
            return [self._by_id.get(i) for i in ids]
        return self._by_id.get(ids)

    async def download_media(self, message, file=None, progress_callback=None, **kwargs):
        size = message.media.document.size or self.payload_size
        payload = b"x" * size
        if file is not None:
            os.makedirs(os.path.dirname(file), exist_ok=True)
            with open(file, "wb") as handle:
                handle.write(payload)
        if progress_callback is not None:
            result = progress_callback(size, size)
            if inspect.isawaitable(result):
                await result
        return file

    async def upload_file(self, file, progress_callback=None, **kwargs):
        size = os.path.getsize(file)
        if progress_callback is not None:
            result = progress_callback(size, size)
            if inspect.isawaitable(result):
                await result
        self._serial += 1
        return InputFile(
            id=2000 + self._serial,
            parts=1,
            name=os.path.basename(file),
            md5_checksum="",
        )

    async def send_file(self, entity, file, caption=None, progress_callback=None, **kwargs):
        self.send_calls.append(
            {"entity": entity, "file": file, "caption": caption, "kwargs": kwargs}
        )
        if isinstance(file, (list, tuple)):
            self._serial += 1
            created = []
            for _item in file:
                self._next_id += 1
                created.append(_Stored(self._next_id, grouped_id=999))
            return created
        self._next_id += 1
        return _Stored(self._next_id)

    async def send_message(self, entity, text="", **kwargs):
        self._next_id += 1
        return _Stored(self._next_id)


@pytest.fixture(autouse=True)
def _reset_save_state():
    db_client._fallback["saved_items"] = []
    db_client._fallback["bot_logs"] = []
    yield
    db_client._fallback["saved_items"] = []
    db_client._fallback["bot_logs"] = []


@pytest.mark.asyncio
async def test_single_media_deep_save_succeeds_at_90_percent_and_records_bytes(
    monkeypatch, policy_store,
):
    _install(monkeypatch, 3_600_000_000)
    labels: list = []
    real_upload = egress.telegram_upload

    def _spy(kind, label):
        labels.append((kind, label))
        return real_upload(kind, label)

    monkeypatch.setattr(egress, "telegram_upload", _spy)
    client = _FakeSaveClient([_FakeMessage(10)])

    result = await save_service.execute_save(client, OWNER, client._by_id[10], "UTC")

    assert getattr(result, "saved", False) is True
    assert len(client.send_calls) == 1
    assert client.send_calls[0]["entity"] == "me"
    assert policy_store["state"]["monthly"]["bytes"] == 1000
    assert ("telegram_self_upload", "deep_save") in labels


@pytest.mark.asyncio
async def test_album_deep_save_succeeds_at_60_percent_and_records_every_member(
    monkeypatch, policy_store,
):
    _install(monkeypatch, 2_400_000_000)
    # The same staged tier still denies an ordinary bulk operation.
    with pytest.raises(bw.OutboundBandwidthPolicyError):
        await bw.ensure_action_allowed(bw.ACTION_BULK_MEDIA, 1)

    labels: list = []
    real_upload = egress.telegram_upload

    def _spy(kind, label):
        labels.append((kind, label))
        return real_upload(kind, label)

    monkeypatch.setattr(egress, "telegram_upload", _spy)
    members = [_FakeMessage(i, grouped_id=4242) for i in (11, 12, 13)]
    client = _FakeSaveClient(members)

    result = await save_service.execute_save(
        client, OWNER, client._by_id[12], "UTC"
    )

    assert getattr(result, "saved", False) is True
    assert len(client.send_calls) == 1
    assert isinstance(client.send_calls[0]["file"], list)
    assert len(client.send_calls[0]["file"]) == 3
    assert client.send_calls[0]["entity"] == "me"
    assert policy_store["state"]["monthly"]["bytes"] == 3000
    assert labels.count(("telegram_self_upload", "album_member")) == 3


@pytest.mark.asyncio
async def test_automatic_media_scope_deep_save_is_still_blocked(
    monkeypatch, policy_store,
):
    _install(monkeypatch, 3_600_000_000)
    client = _FakeSaveClient([_FakeMessage(20)])

    with bw.automatic_media_scope():
        result = await save_service.execute_save(
            client, OWNER, client._by_id[20], "UTC"
        )

    assert getattr(result, "saved", False) is False
    assert "refused by outbound policy" in result
    assert client.send_calls == []
    assert policy_store["state"] == {}


@pytest.mark.asyncio
async def test_deep_save_daily_limit_still_blocks_upload(
    monkeypatch, policy_store,
):
    _install(monkeypatch, 3_600_000_000)
    policy_store["state"] = bw._build_state(
        DAY, bw.DAILY_LIMIT_BYTES, MONTH, 0
    )
    client = _FakeSaveClient([_FakeMessage(30)])

    result = await save_service.execute_save(
        client, OWNER, client._by_id[30], "UTC"
    )

    assert getattr(result, "saved", False) is False
    assert client.send_calls == []


@pytest.mark.asyncio
async def test_deep_save_4gb_hard_limit_still_blocks_before_transfer(
    monkeypatch, policy_store,
):
    _install(monkeypatch, 4_000_000_000)
    client = _FakeSaveClient([_FakeMessage(40)])

    result = await save_service.execute_save(
        client, OWNER, client._by_id[40], "UTC"
    )

    assert getattr(result, "saved", False) is False
    assert "refused by outbound policy" in result
    assert client.send_calls == []
    assert policy_store["state"] == {}


@pytest.mark.asyncio
async def test_deep_save_fail_closed_accounting_blocks_upload(
    monkeypatch, policy_store,
):
    _install(monkeypatch, 3_600_000_000)
    monkeypatch.setattr(bw.repo, "update_field", lambda field, value: False)
    client = _FakeSaveClient([_FakeMessage(50)])

    result = await save_service.execute_save(
        client, OWNER, client._by_id[50], "UTC"
    )

    assert getattr(result, "saved", False) is False
    assert client.send_calls == []
