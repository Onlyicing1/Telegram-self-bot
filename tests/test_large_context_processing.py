"""Exceptional large-context processing regressions.

These tests use the real ``ProviderManager``/``ProviderRegistry`` with scripted
providers and a fake Telegram surface. They pin:
  * normal single-model history requests stay unchanged;
  * oversized histories activate bounded multi-model chunking;
  * chunks are assigned one model each, never broadcast;
  * only failed chunks retry, on another eligible tested model;
  * cooldown/unavailable/disabled models are excluded, exhausted retries fail
    honestly and never return a partial summary;
  * single eligible model and hierarchical intermediate-summary merging;
  * parallel overlap versus a simulated sequential duration;
  * latency tracing and privacy-safe activation/chunk/trace logs;
  * dispatcher loop prevention and preservation of a completed summary;
  * provider success vs confirmed delivery, chat/request isolation.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from backend.helper import symbols as sym

from backend.ai import latency as ai_latency
from backend.ai import model_discovery
from backend.ai.engine.dispatcher import Dispatcher
from backend.ai.engine.result import EngineResult
from backend.ai.providers.base.capabilities import ProviderCapabilities
from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.base.contract import BaseProvider, ProviderResponse
from backend.ai.providers.manager.manager import ProviderManager
from backend.ai.providers.registry.registry import ProviderRegistry
from backend.ai.tools.context import ToolContext
from backend.ai.tools.executor import ToolExecutionResult
from backend.ai.tools.history_ai import SummarizeHistoryTool, TranslateHistoryTool
from backend.services import history_ai_service
from backend.services.history_service import HistoryMessage
from backend.telegram_api.api import TelegramAPI

CHAT = -100555000
OWNER = 7770001
NOW = datetime(2026, 9, 14, 14, 2, tzinfo=timezone.utc)
SECRET_TEXT = "PRIVATE-MESSAGE-BODY-DO-NOT-LOG"


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    ai_latency.reset_for_tests()
    monkeypatch.setattr(history_ai_service, "call_spacing", lambda calls, budget: 0.0)
    monkeypatch.setattr(
        model_discovery, "get_model_context_length",
        lambda provider, model: 2560,
    )
    yield
    ai_latency.reset_for_tests()


# ── Fake Telegram surface ─────────────────────────────────────────────────


class _FakeMessage:
    def __init__(self, mid: int, text: str = "", *, out: bool = True) -> None:
        self.id = mid
        self.chat_id = CHAT
        self.sender_id = OWNER if out else 4242
        self.text = text
        self.date = NOW
        self.media = None
        self.reply_to = None
        self.out = out


class _FakeClient:
    def __init__(self, messages: list[_FakeMessage]) -> None:
        self._messages = list(messages)
        self.calls: list[dict[str, Any]] = []

    async def get_entity(self, chat_id: Any):
        from telethon.tl import types

        return types.User(id=abs(int(chat_id)) or 1, first_name="Fake")

    def iter_messages(self, chat_id: Any, **kwargs: Any):
        self.calls.append({"chat_id": chat_id, **kwargs})
        limit = kwargs.get("limit")
        max_id = kwargs.get("max_id")
        selected = [
            m for m in self._messages
            if max_id is None or m.id < max_id
        ]
        selected.sort(key=lambda m: m.id, reverse=True)
        if limit is not None:
            selected = selected[:limit]

        async def _aiter():
            for item in selected:
                yield item

        return _aiter()


def _conversation(count: int, *, prefix: str = "message", size: int = 400) -> list[_FakeMessage]:
    return [
        _FakeMessage(mid, f"{prefix}{mid} " + "x" * size)
        for mid in range(1, count + 1)
    ]


def _ids_in(payload: str) -> list[int]:
    return [int(m.group(1)) for m in re.finditer(r"\[(\d+)\]", payload)]


def _translating_payload(payload: str) -> str:
    lines = []
    for line in payload.splitlines():
        match = re.match(r"^\s*\[(\d+)\]\s*(.*)$", line)
        if match:
            lines.append(f"[{match.group(1)}] TR:{match.group(2)[:20]}")
    return "\n".join(lines)


class _ScriptedProvider(BaseProvider):
    def __init__(
        self,
        name: str,
        *,
        model: str = "",
        delay: float = 0.0,
        fail_when: Any = None,
        map_reply: Any = None,
        merge_reply: Any = None,
        enabled: bool = True,
    ) -> None:
        super().__init__(
            ProviderConfig(
                provider_name=name,
                enabled=enabled,
                default_model=model or "m1",
                max_tokens=256,
                timeout=5,
            )
        )
        self._name = name
        self.delay = delay
        self.fail_when = fail_when
        self.map_reply = map_reply
        self.merge_reply = merge_reply
        self.calls: list[dict[str, Any]] = []
        self.active = 0
        self.max_active = 0
        self._call_index = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(supports_tools=True)

    async def chat(self, messages, **kwargs):
        loop = asyncio.get_running_loop()
        started = loop.time()
        self._call_index += 1
        call_index = self._call_index
        system = messages[0]["content"] if messages else ""
        payload = messages[-1]["content"] if messages else ""
        model = str(kwargs.get("model") or self.config.default_model)
        kind = "merge" if "merge partial summaries" in system else "map"
        is_translate = "precise translator" in system
        record: dict[str, Any] = {
            "provider": self.name,
            "model": model,
            "kind": kind,
            "system": system,
            "payload": payload,
            "ids": _ids_in(payload),
            "started": started,
            "index": call_index,
        }
        self.calls.append(record)
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            failure = (
                self.fail_when(self, model, kind, payload, call_index)
                if callable(self.fail_when) else None
            )
            if isinstance(failure, ProviderResponse):
                return failure
            if isinstance(failure, dict):
                meta = {"failure_type": "request", "requested_model": model}
                meta.update(failure)
                return ProviderResponse(
                    text=str(
                        meta.get("text") or meta.get("provider_error_message")
                        or meta.get("error") or ""
                    ),
                    provider_name=self.name,
                    success=False,
                    metadata=meta,
                )
            if failure:
                return ProviderResponse(
                    text="",
                    provider_name=self.name,
                    success=False,
                    metadata={"failure_type": "request", "requested_model": model},
                )
            if kind == "merge":
                text = (
                    self.merge_reply(messages, payload)
                    if callable(self.merge_reply) else (self.merge_reply or "FINAL")
                )
            elif is_translate:
                text = _translating_payload(payload)
            else:
                text = (
                    self.map_reply(messages, payload)
                    if callable(self.map_reply)
                    else (self.map_reply or f"PART({self.name}:{model}:{len(record['ids'])})")
                )
            return ProviderResponse(
                text=text, provider_name=self.name, success=True,
                metadata={"model": model, "finish_reason": "stop"},
            )
        finally:
            self.active -= 1
            record["ended"] = loop.time()

    def initialize(self) -> None:
        return None

    def shutdown(self) -> None:
        return None

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    def health(self) -> dict[str, Any]:
        return {"healthy": True}


def _make_manager(
    providers: list[_ScriptedProvider],
    *,
    candidates: dict[str, list[str]] | None = None,
    active: str | None = None,
) -> ProviderManager:
    registry = ProviderRegistry()
    manager = ProviderManager(registry)
    for provider in providers:
        registry.register(provider)
        if candidates is None:
            manager.set_model_candidates(
                provider.name, [provider.config.default_model],
            )
        else:
            manager.set_model_candidates(provider.name, candidates.get(provider.name, []))
    manager.switch_provider(active or providers[0].name)
    return manager


def _context(manager: ProviderManager, client: Any, *, chat_id: int = CHAT) -> ToolContext:
    return ToolContext(
        telegram=TelegramAPI(client),
        owner_id=OWNER,
        tz_str="UTC",
        client=client,
        extra={
            "chat_id": chat_id,
            "provider_manager": manager,
            "request_timeout_s": 240.0,
        },
    )


async def _summarize(manager: ProviderManager, client: Any, count: int):
    context = _context(manager, client)
    return await SummarizeHistoryTool(context).execute(context, {"count": count})


async def _translate(manager: ProviderManager, client: Any, count: int):
    context = _context(manager, client)
    return await TranslateHistoryTool(context).execute(
        context, {"count": count, "language": "fa"},
    )


def _map_calls(provider: _ScriptedProvider) -> list[dict[str, Any]]:
    return [call for call in provider.calls if call["kind"] == "map"]


# ── 1. Normal requests stay unchanged ────────────────────────────────────


@pytest.mark.asyncio
async def test_normal_small_history_uses_single_existing_request_path():
    provider = _ScriptedProvider("p1", model="m1")
    manager = _make_manager([provider])
    result = await _summarize(manager, _FakeClient(_conversation(3, size=20)), 3)

    assert result.success is True
    assert len(provider.calls) == 1
    assert provider.calls[0]["kind"] == "map"
    assert result.data.get("large_context") is None
    assert provider.max_active == 1


def test_conservative_default_budget_when_model_metadata_is_missing():
    safe = history_ai_service._model_safe_input_tokens(
        {"context_limit": 0}, operation=history_ai_service.SUMMARIZE,
    )
    assert safe == int(
        (8192 - 1024 - 1024) * history_ai_service.LARGE_CONTEXT_SAFETY_FACTOR
    )
    assert safe > 0


# ── 2. Oversized history activates and distributes across tested models ──


@pytest.mark.asyncio
async def test_oversized_history_activates_bounded_parallel_chunking_across_models():
    p1 = _ScriptedProvider("p1", model="m1", delay=0.02)
    p2 = _ScriptedProvider("p2", model="m2", delay=0.02)
    p3 = _ScriptedProvider("p3", model="m3", delay=0.02)
    manager = _make_manager([p1, p2, p3])
    result = await _summarize(manager, _FakeClient(_conversation(24)), 24)

    assert result.success is True
    assert result.data["large_context"] is True
    assert result.data["chunks"] > 1
    map_calls = [call for p in (p1, p2, p3) for call in _map_calls(p)]
    assert len(map_calls) == result.data["chunks"]
    # Every chunk is sent to ONE model only (never broadcast).
    seen: dict[int, int] = {}
    for call in map_calls:
        assert call["ids"], "every map call must carry its chunk"
        for mid in call["ids"]:
            seen[mid] = seen.get(mid, 0) + 1
    assert sorted(seen) == list(range(1, 25))
    assert all(count == 1 for count in seen.values()), "a message was broadcast"
    # Work is distributed; no single model owns all map chunks.
    per_model = {p.name: len(_map_calls(p)) for p in (p1, p2, p3)}
    assert all(count > 0 for count in per_model.values()), per_model
    assert max(per_model.values()) < len(map_calls)
    # Bounded concurrency: no more than one in-flight call per model.
    assert all(p.max_active <= 1 for p in (p1, p2, p3))
    # Synthesis is ONE final merge call on an eligible model.
    merge_calls = [call for p in (p1, p2, p3) for call in p.calls if call["kind"] == "merge"]
    assert len(merge_calls) == 1
    assert result.message == "FINAL"


@pytest.mark.asyncio
async def test_untested_provider_default_and_legacy_models_are_not_used():
    p1 = _ScriptedProvider("p1", model="m1")
    p2 = _ScriptedProvider("p2", model="m2")
    untested = _ScriptedProvider("p3", model="m3")
    manager = _make_manager(
        [p1, p2, untested],
        candidates={"p1": ["m1"], "p2": ["m2"]},  # p3 never passed Model Testing
        active="p1",
    )
    result = await _summarize(manager, _FakeClient(_conversation(20)), 20)

    assert result.success is True
    assert result.data["large_context"] is True
    assert untested.calls == []
    assert p1.calls or p2.calls


@pytest.mark.asyncio
async def test_reply_relationships_are_preserved_inside_chunks():
    messages = [
        HistoryMessage(
            message_id=1, chat_id=CHAT, sender_id=1, out=True, date=NOW,
            text="root " + "x" * 80, reply_to_msg_id=None, has_media=False,
            ai_provenance=False,
        ),
        HistoryMessage(
            message_id=2, chat_id=CHAT, sender_id=2, out=False, date=NOW,
            text="reply " + "y" * 80, reply_to_msg_id=1, has_media=False,
            ai_provenance=False,
        ),
        HistoryMessage(
            message_id=3, chat_id=CHAT, sender_id=1, out=True, date=NOW,
            text="later " + "z" * 80, reply_to_msg_id=2, has_media=False,
            ai_provenance=False,
        ),
    ]
    chunks = history_ai_service._large_history_chunks(
        messages, with_attribution=True, token_budget=20, with_ids=True,
    )
    assert [m for chunk in chunks for m in chunk.message_ids] == [1, 2, 3]
    flat = "\n".join(line for chunk in chunks for line in chunk.lines)
    assert "(reply to message 1)" in flat
    assert "(reply to message 2)" in flat


# ── 3. Retries, cooldowns and exhausted fallbacks ────────────────────────


@pytest.mark.asyncio
async def test_failed_chunk_retries_on_another_model_without_repeating_successes():
    p1 = _ScriptedProvider("p1", model="m1")
    p2 = _ScriptedProvider("p2", model="m2")
    failed_once = {"done": False}

    def _fail(p, model, kind, payload, index):
        if p.name == "p1" and kind == "map" and not failed_once["done"]:
            failed_once["done"] = True
            return True
        return False

    p1.fail_when = _fail
    manager = _make_manager([p1, p2])
    result = await _summarize(manager, _FakeClient(_conversation(24)), 24)

    assert result.success is True
    assert result.message == "FINAL"
    map_by_provider = {p.name: _map_calls(p) for p in (p1, p2)}
    failed_call = next(
        call for call in map_by_provider["p1"]
        if call["index"] == min(
            c["index"] for c in p1.calls if c["kind"] == "map"
        )
    )
    failed_ids = set(failed_call["ids"])
    # The failed chunk ran again on p2; every other chunk ran exactly once.
    p2_chunks = [set(call["ids"]) for call in map_by_provider["p2"]]
    assert failed_ids in p2_chunks
    all_chunk_sets = [
        set(call["ids"])
        for p in (p1, p2) for call in _map_calls(p)
    ]
    counts: dict[frozenset[int], int] = {}
    for chunk_ids in all_chunk_sets:
        key = frozenset(chunk_ids)
        counts[key] = counts.get(key, 0) + 1
    for chunk_ids, count in counts.items():
        assert count == (2 if chunk_ids == frozenset(failed_ids) else 1), counts


@pytest.mark.asyncio
async def test_cooling_disabled_and_unavailable_models_are_excluded():
    p1 = _ScriptedProvider("p1", model="m1")
    p2 = _ScriptedProvider("p2", model="m2", enabled=False)
    p3 = _ScriptedProvider("p3", model="m3")
    p4 = _ScriptedProvider("p4", model="m4")
    manager = _make_manager([p1, p2, p3, p4])
    # p3 rate-limited -> model cooldown; p4 -> model unavailable.
    manager._health.record_model_failure("p3", "m3", "rate_limited", 60)
    manager._mark_model_unavailable("p4", "m4")
    pool = manager.context_model_pool(max_models=4)
    reasons = {(item["provider"], item["reason"]) for item in pool["skipped"]}
    assert ("p2", "disabled") in reasons
    assert ("p3", "cooling_down") in reasons
    assert ("p4", "model_unavailable") in reasons
    assert [m["provider"] for m in pool["models"]] == ["p1"]

    result = await _summarize(manager, _FakeClient(_conversation(20)), 20)
    assert result.success is True
    assert p2.calls == [] and p3.calls == [] and p4.calls == []
    assert p1.calls


@pytest.mark.asyncio
async def test_exhausted_fallback_fails_honestly_without_partial_summary():
    p1 = _ScriptedProvider("p1", model="m1", fail_when=lambda *_: True)
    p2 = _ScriptedProvider("p2", model="m2", fail_when=lambda *_: True)
    manager = _make_manager([p1, p2])
    result = await _summarize(manager, _FakeClient(_conversation(20)), 20)

    assert result.success is False
    assert result.data["error"] == history_ai_service.ERROR_PROVIDER
    assert "PART(" not in result.message
    assert "no partial result" in result.message
    # Bounded attempts per chunk: no model receives the same chunk twice, and
    # no more than the attempt cap (3) is ever spent on one chunk.
    chunk_counts: dict[frozenset[int], int] = {}
    for p in (p1, p2):
        for call in _map_calls(p):
            key = frozenset(call["ids"])
            chunk_counts[key] = chunk_counts.get(key, 0) + 1
    assert chunk_counts
    assert max(chunk_counts.values()) <= history_ai_service.LARGE_CONTEXT_MAX_ATTEMPTS
    assert all(p.calls for p in (p1, p2))


@pytest.mark.asyncio
async def test_single_eligible_model_processes_all_chunks_sequentially():
    p1 = _ScriptedProvider("p1", model="m1", delay=0.005)
    manager = _make_manager(
        [p1, _ScriptedProvider("p2", model="m2")],
        candidates={"p1": ["m1"]},  # only one tested model
    )
    result = await _summarize(manager, _FakeClient(_conversation(20)), 20)

    assert result.success is True
    assert result.data["chunks"] > 1
    assert p1.max_active == 1
    assert len(_map_calls(p1)) == result.data["chunks"]
    assert len([c for c in p1.calls if c["kind"] == "merge"]) == 1
    sent = [mid for call in _map_calls(p1) for mid in call["ids"]]
    assert sorted(sent) == list(range(1, 21))


# ── 4. Translation and hierarchical synthesis ────────────────────────────


@pytest.mark.asyncio
async def test_large_translation_uses_bounded_chunking_and_preserves_ids():
    p1 = _ScriptedProvider("p1", model="m1")
    p2 = _ScriptedProvider("p2", model="m2")
    manager = _make_manager([p1, p2])
    result = await _translate(manager, _FakeClient(_conversation(20)), 20)

    assert result.success is True
    assert result.data["large_context"] is True
    assert result.data["chunks"] > 1
    assert p1.calls or p2.calls
    assert all(call["kind"] == "map" for p in (p1, p2) for call in p.calls)
    lines = result.message.splitlines()
    assert len(lines) == 20
    for index, line in enumerate(lines, 1):
        assert line.startswith(f"[{index}] TR:")


@pytest.mark.asyncio
async def test_oversized_intermediate_summaries_merge_hierarchically(caplog):
    p1 = _ScriptedProvider("p1", model="m1", map_reply="S" * 3000)
    p2 = _ScriptedProvider("p2", model="m2", map_reply="S" * 3000)
    manager = _make_manager([p1, p2])
    caplog.set_level(logging.INFO, logger="backend.services.history_ai_service")
    result = await _summarize(manager, _FakeClient(_conversation(8)), 8)

    assert result.success is True
    assert result.message == "FINAL"
    assert result.data["large_context"] is True
    merge_calls = [
        call for p in (p1, p2) for call in p.calls if call["kind"] == "merge"
    ]
    assert len(merge_calls) >= 3, "oversized partials need batched intermediate merges"
    trace_lines = [
        rec.getMessage() for rec in caplog.records
        if "AI_LARGE_CONTEXT_TRACE" in rec.getMessage()
    ]
    assert trace_lines
    assert "hierarchical=true" in trace_lines[-1]
    assert "synthesis_levels=2" in trace_lines[-1]


# ── 5. Parallel vs simulated sequential with controlled delay ────────────


@pytest.mark.asyncio
async def test_controlled_delay_parallel_execution_overlaps_and_beats_sequential_sum():
    delay = 0.08
    p1 = _ScriptedProvider("p1", model="m1", delay=delay)
    p2 = _ScriptedProvider("p2", model="m2", delay=delay)
    manager = _make_manager([p1, p2])
    loop = asyncio.get_running_loop()
    started = loop.time()
    result = await _summarize(manager, _FakeClient(_conversation(24)), 24)
    wall = loop.time() - started

    assert result.success is True
    all_calls = [call for p in (p1, p2) for call in p.calls]
    # Sum of measured call durations is the simulated sequential envelope.
    sequential_sum = sum(max(0.0, call["ended"] - call["started"]) for call in all_calls)
    assert len(all_calls) >= 4
    assert all(p.max_active <= 1 for p in (p1, p2)), "per-model concurrency must stay 1"
    assert wall < sequential_sum, (
        f"parallel wall {wall:.3f}s should beat sequential sum {sequential_sum:.3f}s"
    )
    # Overlap really happened: at least one call started before another ended.
    overlapping = any(
        a["started"] < b["ended"] and b["started"] < a["ended"]
        for i, a in enumerate(all_calls) for b in all_calls[i + 1:]
    )
    assert overlapping


# ── 6. Observability and privacy ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_latency_trace_and_logs_cover_large_context_without_private_content(caplog):
    p1 = _ScriptedProvider("p1", model="m1")
    p2 = _ScriptedProvider("p2", model="m2")
    manager = _make_manager([p1, p2])
    caplog.set_level(logging.INFO, logger="backend.services.history_ai_service")
    messages = [
        _FakeMessage(mid, f"{SECRET_TEXT} {mid} " + "x" * 400)
        for mid in range(1, 21)
    ]
    trace = ai_latency.begin("large-obs-1")
    result = await _summarize(manager, _FakeClient(messages), 20)
    snapshot = ai_latency.finish(trace, outcome="success")

    assert result.success is True
    meta = snapshot["meta"]
    assert meta["activation_reason"] == "context_exceeds_safe_input_budget"
    assert meta["estimated_input_tokens"] > 0
    assert meta["chunk_count"] > 1
    assert meta["concurrency"] >= 1
    assert meta["chunk_budget"] > 0
    assert meta["model_count"] >= 1
    assert "provider:model" not in meta["model_assignment"]
    assert "," in meta["model_assignment"] or meta["model_count"] == 1
    assert meta["retries"] >= 0
    assert meta["failures"] >= 0
    assert meta["chunks_completed"] == meta["chunk_count"]
    assert meta["synthesis_ms"] >= 0.0
    assert meta["total_latency_ms"] > 0.0
    stages = [stage["name"] for stage in snapshot["stages"]]
    assert "large_context" in stages
    assert "large_context_activation" in stages
    assert "large_context_chunk" in stages
    assert "large_context_synthesis" in stages
    chunk_stage = next(
        stage for stage in snapshot["stages"] if stage["name"] == "large_context_chunk"
    )
    assert chunk_stage["duration_ms"] >= 0.0
    assert chunk_stage["meta"]["provider"]
    assert chunk_stage["meta"]["model"]
    assert chunk_stage["meta"]["chunk_index"] >= 0
    assert chunk_stage["meta"]["attempt"] == 1

    logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "AI_LARGE_CONTEXT_ACTIVATED" in logs
    assert "AI_LARGE_CONTEXT_TRACE" in logs
    assert "AI_LARGE_CONTEXT_CALL" in logs
    assert SECRET_TEXT not in logs
    assert "x" * 100 not in logs
    # Activation logs carry no message content and no request-private ids.
    activation_line = next(
        rec.getMessage() for rec in caplog.records
        if "AI_LARGE_CONTEXT_ACTIVATED" in rec.getMessage()
    )
    assert "estimated_input_tokens=" in activation_line
    assert "activation_reason=" in activation_line
    assert "model_assignment=" in activation_line
    assert "chunk_count=" in activation_line


# ── 7. Dispatcher loop prevention and completed-summary preservation ─────


class _StubExecutor:
    def __init__(self) -> None:
        self.calls: list[list[dict[str, Any]]] = []
        self._context = ToolContext(telegram=None, owner_id=OWNER, tz_str="UTC")

    async def execute_calls(self, tool_calls, **_kwargs):
        self.calls.append([dict(call) for call in tool_calls])
        results = []
        for call in tool_calls:
            args = call.get("arguments") or {}
            results.append(ToolExecutionResult(
                tool_name=str(call.get("name") or ""),
                success=True,
                message=f"SUMMARY-{args.get('count', 'x')}",
                data={"operation": "summarize"},
            ))
        return results


class _SequenceProvider(BaseProvider):
    def __init__(self, responses: list[ProviderResponse]) -> None:
        super().__init__(ProviderConfig(
            provider_name="seq", enabled=True, default_model="m1",
        ))
        self._responses = list(responses)
        self.calls = 0

    @property
    def name(self) -> str:
        return "seq"

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(supports_tools=True)

    async def chat(self, messages, **kwargs):
        self.calls += 1
        if self._responses:
            return self._responses.pop(0)
        return ProviderResponse(text="unexpected extra round", provider_name="seq", success=True)

    def initialize(self) -> None:
        return None

    def shutdown(self) -> None:
        return None

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    def health(self) -> dict[str, Any]:
        return {"healthy": True}


def _dispatcher_with(provider: _SequenceProvider, executor: _StubExecutor) -> Dispatcher:
    from backend.ai.engine.hooks import NOOP_HOOKS
    from backend.ai.engine.metrics import EngineMetrics

    manager = ProviderManager()
    manager.register_provider(provider)
    manager.switch_provider(provider.name)
    manager._fallback_chain = []

    conversation = MagicMock()
    session = MagicMock()
    session.session_id = "s"
    session.owner_id = OWNER
    session.active_provider = provider.name
    conversation.get_session.return_value = session
    conversation.restore_history = AsyncMock(return_value=0)
    conversation.get_history.return_value = []

    prompt_builder = MagicMock()
    package = MagicMock()
    package.system_prompt = "sys"
    package.runtime_context = ""
    package.conversation_context = ""
    package.tool_context = ""
    package.user_input = "summarize"
    package.estimated_tokens.estimated_input_tokens = 5
    package.estimated_tokens.prompt_size_chars = 10
    prompt_builder.build.return_value = package

    dispatcher = Dispatcher(
        conversation, prompt_builder, manager, NOOP_HOOKS, EngineMetrics(),
        tool_executor=executor,
    )
    return dispatcher


def _ai_request():
    from backend.ai.session.request import AIRequest

    return AIRequest(
        session_id="s", message_id=1, owner_id=OWNER,
        user_message="summarize the last 10 messages", chat_id=CHAT,
        request_id="loop-1",
    )


def _tool_call(call_id: str, count: int) -> dict[str, Any]:
    return {
        "id": call_id,
        "name": "summarize_history",
        "arguments": {"count": count},
    }


@pytest.mark.asyncio
async def test_repeated_identical_history_tool_call_is_not_executed_twice():
    provider = _SequenceProvider([
        ProviderResponse(
            text="", provider_name="seq", success=True,
            tool_calls=[_tool_call("c1", 10)],
        ),
        ProviderResponse(
            text="", provider_name="seq", success=True,
            tool_calls=[_tool_call("c2", 10)],
        ),
    ])
    executor = _StubExecutor()
    dispatcher = _dispatcher_with(provider, executor)
    result = await dispatcher.dispatch(_ai_request())

    assert result.success is True
    assert result.response == "SUMMARY-10"
    assert len(executor.calls) == 1
    assert provider.calls == 2
    assert result.metadata.get("history_tool_calls_suppressed", 0) >= 1


@pytest.mark.asyncio
async def test_history_tool_execution_cap_stops_repeated_reprocessing():
    provider = _SequenceProvider([
        ProviderResponse(
            text="", provider_name="seq", success=True,
            tool_calls=[_tool_call("c1", 10)],
        ),
        ProviderResponse(
            text="", provider_name="seq", success=True,
            tool_calls=[_tool_call("c2", 11)],
        ),
        ProviderResponse(
            text="", provider_name="seq", success=True,
            tool_calls=[_tool_call("c3", 12)],
        ),
    ])
    executor = _StubExecutor()
    dispatcher = _dispatcher_with(provider, executor)
    result = await dispatcher.dispatch(_ai_request())

    assert result.success is True
    assert len(executor.calls) == 2
    assert result.response == "SUMMARY-11"
    assert "history_call_cap" in " ".join(
        result.metadata.get("warnings", []) or []
    ) or result.metadata.get("history_tool_calls_suppressed", 0) >= 1


@pytest.mark.asyncio
async def test_failed_continuation_after_completed_summary_still_returns_summary():
    provider = _SequenceProvider([
        ProviderResponse(
            text="", provider_name="seq", success=True,
            tool_calls=[_tool_call("c1", 10)],
        ),
        ProviderResponse(
            text="", provider_name="seq", success=False,
            metadata={"failure_type": "request"},
        ),
    ])
    executor = _StubExecutor()
    dispatcher = _dispatcher_with(provider, executor)
    result = await dispatcher.dispatch(_ai_request())

    assert result.success is True
    assert result.response == "SUMMARY-10"
    assert len(executor.calls) == 1
    assert result.metadata.get("verbatim_read_recovered_from_continuation_failure") is True


# ── 8. Provider success vs confirmed delivery ────────────────────────────


@pytest.mark.asyncio
async def test_delivery_failure_is_distinct_from_provider_success(monkeypatch):
    from backend.bot.handlers import ai_unified
    from backend.ai.tools.delivery import DeliveryResult

    class _Engine:
        provider_manager = MagicMock()

        async def execute(self, request, status_callback=None):
            return EngineResult(
                success=True, provider="test", model="m", latency=0.01,
                response="answer",
                metadata={
                    "provider_call_count": 1, "retry_count": 0,
                    "tool_call_count": 0, "finish_state": "text",
                    "request_id": request.request_id,
                },
            )

    monkeypatch.setattr(ai_unified, "_get_engine", lambda: _Engine())
    monkeypatch.setattr(ai_unified, "_restore_config", AsyncMock())
    monkeypatch.setattr(ai_unified, "_load_telegram_chat_context", AsyncMock(return_value=None))
    deliver = AsyncMock(return_value=DeliveryResult(False, 0, 1, error="telegram down"))
    monkeypatch.setattr("backend.ai.tools.delivery.deliver_response", deliver)

    event = MagicMock()
    event.chat_id = -100
    event.message.id = 5
    event.edit = AsyncMock()
    event.reply = AsyncMock()

    await ai_unified._execute_ai(event, OWNER, "hello", "Nova", "UTC")
    snapshot = ai_latency.recent(1)[0]

    assert snapshot["meta"]["provider_success"] is True
    assert snapshot["meta"]["delivery_confirmed"] is False
    assert snapshot["meta"]["delivery_outcome"] == "failed"
    delivery_stage = next(
        stage for stage in snapshot["stages"]
        if stage["name"] == "telegram_delivery"
    )
    assert delivery_stage["meta"]["success"] is False
    assert deliver.await_count == 1


# ── 9. Chat / request isolation ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_concurrent_large_requests_keep_chat_and_trace_isolation():
    chat_a = -100111
    chat_b = -100222
    p_a = _ScriptedProvider("pa", model="ma", delay=0.01)
    p_b = _ScriptedProvider("pb", model="mb", delay=0.01)
    manager_a = _make_manager([p_a])
    manager_b = _make_manager([p_b])
    client_a = _FakeClient([
        _FakeMessage(mid, f"chatA{mid} " + "a" * 400) for mid in range(1, 21)
    ])
    client_b = _FakeClient([
        _FakeMessage(mid, f"chatB{mid} " + "b" * 400) for mid in range(101, 121)
    ])

    async def _run(manager, client, chat_id, rid):
        trace = ai_latency.begin(rid)
        context = _context(manager, client, chat_id=chat_id)
        result = await SummarizeHistoryTool(context).execute(context, {"count": 20})
        snapshot = ai_latency.finish(trace, outcome="success" if result.success else "failed")
        return result, snapshot

    (result_a, snap_a), (result_b, snap_b) = await asyncio.gather(
        _run(manager_a, client_a, chat_a, "iso-a"),
        _run(manager_b, client_b, chat_b, "iso-b"),
    )

    assert result_a.success is True and result_b.success is True
    assert result_a.data["large_context"] is True
    assert result_b.data["large_context"] is True
    ids_a = {mid for call in p_a.calls for mid in call["ids"]}
    ids_b = {mid for call in p_b.calls for mid in call["ids"]}
    assert ids_a == set(range(1, 21))
    assert ids_b == set(range(101, 121))
    assert not (ids_a & ids_b)
    assert snap_a["id"] == "iso-a"
    assert snap_b["id"] == "iso-b"
    assert snap_a["meta"]["chunk_count"] == result_a.data["chunks"]
    assert snap_b["meta"]["chunk_count"] == result_b.data["chunks"]


# ── 10. Dynamic shared queue and error-specific recovery ─────────────────


def _context_model(provider: _ScriptedProvider, index: int = 0) -> history_ai_service._ContextModel:
    return history_ai_service._ContextModel(
        provider=provider.name,
        model=provider.config.default_model,
        source="primary" if index == 0 else "tested_pool",
        context_limit=16000,
        safe_input_tokens=6000,
        average_latency_s=0.0,
        requests=0,
        success_rate=1.0,
    )


@pytest.mark.asyncio
async def test_dynamic_queue_only_uses_tested_available_models():
    p1 = _ScriptedProvider("p1", model="m1")
    p2 = _ScriptedProvider("p2", model="m2")
    untested = _ScriptedProvider("p3", model="m3")
    manager = _make_manager(
        [p1, p2, untested],
        candidates={"p1": [], "p2": [], "p3": []},
        active="p1",
    )
    manager.replace_tested_models({"p1": ["m1"], "p2": ["m2"]})
    pool = manager.context_model_pool(max_models=4)
    assert {(m["provider"], m["model"]) for m in pool["models"]} == {
        ("p1", "m1"), ("p2", "m2"),
    }
    result = await _summarize(manager, _FakeClient(_conversation(24)), 24)
    assert result.success is True
    assert untested.calls == []
    used = {(c["provider"], c["model"]) for p in (p1, p2) for c in p.calls}
    assert used and used <= {("p1", "m1"), ("p2", "m2")}

    # The configured primary is NOT eligible until Model Testing proves it.
    untested_primary = _ScriptedProvider("pu", model="mu")
    tested_other = _ScriptedProvider("pt", model="mt")
    manager2 = _make_manager(
        [untested_primary, tested_other],
        candidates={"pu": [], "pt": []},
        active="pu",
    )
    manager2.replace_tested_models({"pt": ["mt"]})
    result2 = await _summarize(manager2, _FakeClient(_conversation(20)), 20)
    assert result2.success is True
    assert untested_primary.calls == []
    assert tested_other.calls


@pytest.mark.asyncio
async def test_fast_model_takes_additional_pending_chunks():
    slow = _ScriptedProvider("slow", model="ms", delay=0.12)
    fast = _ScriptedProvider("fast", model="mf", delay=0.005)
    manager = _make_manager([slow, fast])
    result = await _summarize(manager, _FakeClient(_conversation(24)), 24)

    assert result.success is True
    slow_maps = _map_calls(slow)
    fast_maps = _map_calls(fast)
    assert slow_maps and fast_maps
    assert len(fast_maps) > len(slow_maps)
    assert any(
        call["started"] < slow_maps[0]["ended"] for call in fast_maps
    ), "fast model must take pending work while the slow model is busy"


@pytest.mark.asyncio
async def test_slow_model_does_not_block_other_available_models():
    slow = _ScriptedProvider("slow", model="ms", delay=0.12)
    fast = _ScriptedProvider("fast", model="mf", delay=0.005)
    manager = _make_manager([slow, fast])
    result = await _summarize(manager, _FakeClient(_conversation(24)), 24)

    assert result.success is True
    slow_maps = _map_calls(slow)
    fast_maps = _map_calls(fast)
    assert len(fast_maps) >= 2
    assert fast_maps[-1]["ended"] < slow_maps[0]["ended"]
    assert slow.max_active <= 1 and fast.max_active <= 1


@pytest.mark.asyncio
async def test_same_provider_models_respect_provider_concurrency_limit():
    p1 = _ScriptedProvider("p1", model="m1", delay=0.01)
    p2 = _ScriptedProvider("p2", model="m2", delay=0.01)
    manager = _make_manager(
        [p1, p2], candidates={"p1": ["m1", "m2"], "p2": ["m2"]},
    )
    result = await _summarize(manager, _FakeClient(_conversation(60)), 60)

    assert result.success is True
    assert p1.max_active <= history_ai_service.LARGE_CONTEXT_PER_PROVIDER_CONCURRENCY
    p1_models = {call["model"] for call in _map_calls(p1)}
    assert p1_models <= {"m1", "m2"}
    assert len(p1_models) >= 2, "both same-provider models can share work, one at a time"


@pytest.mark.asyncio
async def test_rate_limit_cools_model_and_work_continues_on_another_provider():
    failed = {"done": False}

    def _rate_limit(p, model, kind, payload, index):
        if p.name == "p1" and kind == "map" and not failed["done"]:
            failed["done"] = True
            return {
                "failure_type": "rate_limited", "http_status": 429,
                "retry_after": 60, "error": "429 rate limit exceeded",
            }
        return False

    p1 = _ScriptedProvider("p1", model="m1", fail_when=_rate_limit)
    p2 = _ScriptedProvider("p2", model="m2", delay=0.005)
    manager = _make_manager([p1, p2])
    result = await _summarize(manager, _FakeClient(_conversation(24)), 24)

    assert result.success is True
    p1_maps = _map_calls(p1)
    assert len(p1_maps) == 1
    failed_ids = set(p1_maps[0]["ids"])
    p2_ids = {mid for call in _map_calls(p2) for mid in call["ids"]}
    assert failed_ids <= p2_ids
    assert p2_ids == set(range(1, 25))
    assert not manager.context_model_eligible("p1", "m1")


@pytest.mark.asyncio
async def test_model_not_found_is_excluded_and_chunk_is_requeued():
    failed = {"done": False}

    def _not_found(p, model, kind, payload, index):
        if p.name == "p1" and kind == "map" and not failed["done"]:
            failed["done"] = True
            return {
                "failure_type": "model_not_found", "http_status": 404,
                "error": "model not found",
            }
        return False

    p1 = _ScriptedProvider("p1", model="m1", fail_when=_not_found)
    p2 = _ScriptedProvider("p2", model="m2")
    manager = _make_manager([p1, p2])
    result = await _summarize(manager, _FakeClient(_conversation(24)), 24)

    assert result.success is True
    p1_maps = _map_calls(p1)
    assert len(p1_maps) == 1
    failed_ids = set(p1_maps[0]["ids"])
    p2_success = [set(call["ids"]) for call in _map_calls(p2)]
    assert failed_ids in p2_success
    assert {mid for call in p2_success for mid in call} == set(range(1, 25))
    assert not manager.context_model_eligible("p1", "m1")


@pytest.mark.asyncio
async def test_context_length_failure_splits_boundedly_and_recovers(caplog):
    failed = {"done": False}

    def _too_long(p, model, kind, payload, index):
        if p.name == "p1" and kind == "map" and not failed["done"]:
            failed["done"] = True
            return {
                "failure_type": "request", "http_status": 400,
                "error": "input length exceeds maximum context length",
            }
        return False

    p1 = _ScriptedProvider("p1", model="m1", fail_when=_too_long)
    manager = _make_manager([p1])
    caplog.set_level(logging.INFO, logger="backend.services.history_ai_service")
    result = await _summarize(manager, _FakeClient(_conversation(20)), 20)

    assert result.success is True
    assert result.message == "FINAL"
    initial_chunks = result.data["chunks"]
    assert initial_chunks > 1
    assert len(_map_calls(p1)) > initial_chunks
    assert any(
        "AI_LARGE_CONTEXT_SPLIT" in rec.getMessage() for rec in caplog.records
    )


def test_oversized_single_message_split_preserves_id_reply_and_content():
    body = "x" * 2000
    line = f"[42] {body} (reply to message 7)"
    pieces = history_ai_service._split_rendered_line(line, 120)
    assert len(pieces) > 1
    assert all(
        piece.startswith("[42] ") and piece.endswith(" (reply to message 7)")
        for piece in pieces
    )
    inner = "".join(
        piece[len("[42] "):-len(" (reply to message 7)")] for piece in pieces
    )
    assert inner == body
    parsed = history_ai_service._parse_translation("[42] A\n[42] B", (42,))
    assert parsed[42] == "A B"


@pytest.mark.asyncio
async def test_successful_chunks_are_never_reprocessed_after_failure():
    failed = {"done": False}

    def _fail_once(p, model, kind, payload, index):
        if p.name == "p1" and kind == "map" and not failed["done"]:
            failed["done"] = True
            return {
                "failure_type": "rate_limited", "http_status": 429,
                "retry_after": 60, "error": "429 rate limit",
            }
        return False

    p1 = _ScriptedProvider("p1", model="m1", fail_when=_fail_once)
    p2 = _ScriptedProvider("p2", model="m2")
    manager = _make_manager([p1, p2])
    result = await _summarize(manager, _FakeClient(_conversation(24)), 24)

    assert result.success is True
    p1_failed_ids = set(_map_calls(p1)[0]["ids"])
    p2_calls = _map_calls(p2)
    p2_sets = [set(call["ids"]) for call in p2_calls]
    assert all(a.isdisjoint(b) for i, a in enumerate(p2_sets) for b in p2_sets[i + 1:])
    assert {mid for ids in p2_sets for mid in ids} == set(range(1, 25))
    count = sum(1 for ids in p2_sets if ids == p1_failed_ids)
    assert count == 1, "the failed chunk is retried once; completed chunks are kept"
    assert len(p1.calls) == 1


@pytest.mark.asyncio
async def test_out_of_order_completion_keeps_chronological_synthesis():
    captured: list[str] = []

    def _merge(messages, payload):
        captured.append(payload)
        return "FINAL"

    def _map(messages, payload):
        ids = _ids_in(payload)
        return "SUM" + "".join(f"[{mid}]" for mid in ids)

    p1 = _ScriptedProvider("p1", model="m1", delay=0.10, map_reply=_map, merge_reply=_merge)
    p2 = _ScriptedProvider("p2", model="m2", delay=0.001, map_reply=_map, merge_reply=_merge)
    manager = _make_manager([p1, p2])
    result = await _summarize(manager, _FakeClient(_conversation(24)), 24)

    assert result.success is True
    assert result.message == "FINAL"
    assert len(captured) == 1
    p1_maps = _map_calls(p1)
    p2_maps = _map_calls(p2)
    assert p1_maps and p2_maps
    assert min(call["ended"] for call in p2_maps) < p1_maps[0]["ended"]
    merge_ids = _ids_in(captured[0])
    assert merge_ids
    assert merge_ids == sorted(merge_ids), "synthesis must be chronological"


@pytest.mark.asyncio
async def test_all_providers_unavailable_terminates_within_bounded_limits():
    p1 = _ScriptedProvider(
        "p1", model="m1",
        fail_when=lambda *_: {
            "failure_type": "rate_limited", "http_status": 429,
            "retry_after": 60, "error": "429 rate limit",
        },
    )
    p2 = _ScriptedProvider(
        "p2", model="m2",
        fail_when=lambda *_: {
            "failure_type": "auth", "http_status": 401, "error": "invalid api key",
        },
    )
    manager = _make_manager([p1, p2])
    loop = asyncio.get_running_loop()
    started = loop.time()
    result = await _summarize(manager, _FakeClient(_conversation(20)), 20)
    elapsed = loop.time() - started

    assert result.success is False
    assert result.data["error"] == history_ai_service.ERROR_PROVIDER
    assert "no partial result" in result.message
    assert elapsed < 2.0
    assert len(p1.calls) + len(p2.calls) <= 2


@pytest.mark.asyncio
async def test_fallback_disabled_and_shared_enabled_semantics_remain_correct(
    caplog,
):
    p1 = _ScriptedProvider("p1", model="m1")
    p2 = _ScriptedProvider("p2", model="m2")
    manager = _make_manager([p1, p2])
    manager.apply_fallback_settings({"enabled": False})
    pool = manager.context_model_pool(max_models=4)
    assert pool["fallback_enabled"] is False
    assert [(m["provider"], m["model"]) for m in pool["models"]] == [("p1", "m1")]

    caplog.set_level(logging.INFO)
    result = await _summarize(manager, _FakeClient(_conversation(20)), 20)

    assert result.success is True
    assert p1.calls and p2.calls == []
    routing_logs = [
        rec.getMessage() for rec in caplog.records
        if "TASK_MODEL_ROUTING_POOL" in rec.getMessage()
    ]
    assert routing_logs
    assert all("fallback=false" in line for line in routing_logs)
    assert all("shared_enabled=false" in line for line in routing_logs)

    p1b = _ScriptedProvider("p1b", model="m1b")
    p2b = _ScriptedProvider("p2b", model="m2b")
    manager_b = _make_manager([p1b, p2b])
    result_b = await _summarize(manager_b, _FakeClient(_conversation(24)), 24)
    assert result_b.success is True
    assert p1b.calls and p2b.calls, "enabled shared pool keeps multi-model routing"


@pytest.mark.asyncio
async def test_large_context_synthesis_has_no_duplicate_tool_calls():
    p1 = _ScriptedProvider("p1", model="m1")
    p2 = _ScriptedProvider("p2", model="m2")
    manager = _make_manager([p1, p2])
    summary = await _summarize(manager, _FakeClient(_conversation(24)), 24)
    assert summary.success is True
    merges = [
        call for p in (p1, p2) for call in p.calls if call["kind"] == "merge"
    ]
    assert len(merges) == 1

    provider = _SequenceProvider([
        ProviderResponse(
            text="", provider_name="seq", success=True,
            tool_calls=[_tool_call("c1", 24)],
        ),
        ProviderResponse(
            text="", provider_name="seq", success=True,
            tool_calls=[_tool_call("c2", 24)],
        ),
    ])
    executor = _StubExecutor()
    dispatcher = _dispatcher_with(provider, executor)
    result = await dispatcher.dispatch(_ai_request())
    assert result.success is True
    assert result.response == "SUMMARY-24"
    assert len(executor.calls) == 1


@pytest.mark.asyncio
async def test_delivery_failure_is_not_confirmed_success(monkeypatch):
    from backend.bot.handlers import ai_unified
    from backend.ai.tools.delivery import DeliveryResult

    class _Engine:
        provider_manager = MagicMock()

        async def execute(self, request, status_callback=None):
            return EngineResult(
                success=True, provider="test", model="m", latency=0.01,
                response="large final answer",
                metadata={
                    "provider_call_count": 1, "retry_count": 0,
                    "tool_call_count": 0, "finish_state": "text",
                    "request_id": request.request_id,
                },
            )

    monkeypatch.setattr(ai_unified, "_get_engine", lambda: _Engine())
    monkeypatch.setattr(ai_unified, "_restore_config", AsyncMock())
    monkeypatch.setattr(ai_unified, "_load_telegram_chat_context", AsyncMock(return_value=None))
    deliver = AsyncMock(return_value=DeliveryResult(False, 0, 1, error="telegram failed"))
    monkeypatch.setattr("backend.ai.tools.delivery.deliver_response", deliver)

    event = MagicMock()
    event.chat_id = -100
    event.message.id = 5
    event.edit = AsyncMock()
    event.reply = AsyncMock()
    await ai_unified._execute_ai(event, OWNER, "summarize", "Nova", "UTC")
    snapshot = ai_latency.recent(1)[0]
    assert snapshot["meta"]["provider_success"] is True
    assert snapshot["meta"]["delivery_confirmed"] is False
    assert snapshot["meta"]["delivery_outcome"] == "failed"
    assert deliver.await_count == 1


@pytest.mark.asyncio
async def test_cancellation_and_deadline_clean_up_inflight_tasks(monkeypatch):
    monkeypatch.setattr(history_ai_service, "call_timeout", lambda deadline: 5.0)
    loop = asyncio.get_running_loop()

    p_deadline = _ScriptedProvider("pd", model="md", delay=10.0)
    manager_deadline = _make_manager([p_deadline])
    with pytest.raises(history_ai_service.HistoryAIError):
        await history_ai_service._execute_large_batches(
            manager_deadline, ["payload"], [100], [_context_model(p_deadline)],
            system="sys", operation=history_ai_service.SUMMARIZE,
            request_id="deadline-cleanup", deadline=loop.time() + 0.15,
            budget_s=0.15, stage_name="large_context_chunk",
        )
    await asyncio.sleep(0)
    assert p_deadline.active == 0
    assert p_deadline.calls and p_deadline.calls[-1].get("ended") is not None

    p_cancel = _ScriptedProvider("pc", model="mc", delay=10.0)
    manager_cancel = _make_manager([p_cancel])

    async def _work():
        return await history_ai_service._execute_large_batches(
            manager_cancel, ["payload"], [100], [_context_model(p_cancel)],
            system="sys", operation=history_ai_service.SUMMARIZE,
            request_id="cancel-cleanup", deadline=loop.time() + 10.0,
            budget_s=10.0, stage_name="large_context_chunk",
        )

    task = asyncio.create_task(_work())
    for _ in range(100):
        if p_cancel.active:
            break
        await asyncio.sleep(0.005)
    assert p_cancel.active == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert p_cancel.active == 0
    assert p_cancel.calls and p_cancel.calls[-1].get("ended") is not None


@pytest.mark.asyncio
async def test_regression_52k_tokens_11_chunks_mixed_failures_recovers():
    def _failure_once(name: str, response: dict[str, Any]):
        flag = {"done": False}

        def _callback(p, model, kind, payload, index):
            if p.name == name and not flag["done"]:
                flag["done"] = True
                return response
            return False

        return _callback

    healthy = _ScriptedProvider(
        "p0", model="m0", delay=0.001,
        map_reply=lambda messages, payload: payload[:8],
    )
    echo = lambda messages, payload: payload[:8]
    rate_limited = _ScriptedProvider(
        "p1", model="m1", delay=0.001, map_reply=echo,
        fail_when=_failure_once("p1", {
            "failure_type": "rate_limited", "http_status": 429,
            "retry_after": 60, "error": "429 rate limit",
        }),
    )
    not_found = _ScriptedProvider(
        "p2", model="m2", delay=0.001, map_reply=echo,
        fail_when=_failure_once("p2", {
            "failure_type": "model_not_found", "http_status": 404,
            "error": "model not found",
        }),
    )
    too_long = _ScriptedProvider(
        "p3", model="m3", delay=0.001, map_reply=echo,
        fail_when=_failure_once("p3", {
            "failure_type": "request", "http_status": 400,
            "error": "input length exceeds maximum context length",
        }),
    )
    providers = [healthy, rate_limited, not_found, too_long]
    manager = _make_manager(providers)
    models = [_context_model(provider, index) for index, provider in enumerate(providers)]
    payloads = [
        f"CHUNK{index:02d} " + "x" * (19093 - len(f"CHUNK{index:02d} "))
        for index in range(11)
    ]
    tokens = [history_ai_service._estimate_tokens(payload) for payload in payloads]
    assert len(payloads) == 11
    assert 52_000 <= sum(tokens) <= 53_000, sum(tokens)
    loop = asyncio.get_running_loop()
    results, stats = await history_ai_service._execute_large_batches(
        manager, payloads, tokens, models,
        system="sys", operation=history_ai_service.SUMMARIZE,
        request_id="233b79b9abb0-regression", deadline=loop.time() + 10.0,
        budget_s=10.0, stage_name="large_context_chunk",
    )

    assert len(results) == 11
    assert [str(item)[:8] for item in results] == [
        f"CHUNK{index:02d}" for index in range(11)
    ]
    assert stats["chunks_total"] == 11
    assert stats["chunks_completed"] == 11
    assert stats["chunks_failed"] == 0
    assert stats["failures"] >= 3
    assert stats["retries"] >= 3
    reasons = stats["reassignment_reasons"]
    assert reasons.get("rate_limit", 0) >= 1
    assert reasons.get("model_not_found", 0) >= 1
    assert reasons.get("context_length", 0) >= 1
    assert len(healthy.calls) > 1
    assert len(rate_limited.calls) == 1
    assert len(not_found.calls) == 1
    assert len(too_long.calls) == 1


# ── 11. Resilient adaptive synthesis ────────────────────────────────────


@pytest.mark.asyncio
async def test_all_chunks_succeed_then_final_synthesis_fails_once_and_recovers():
    failed = {"done": False}

    def _fail_merge(p, model, kind, payload, index):
        if p.name == "p1" and kind == "merge" and not failed["done"]:
            failed["done"] = True
            return {
                "failure_type": "rate_limited", "http_status": 429,
                "retry_after": 60, "error": "429 rate limit exceeded",
            }
        return False

    p1 = _ScriptedProvider("p1", model="m1", fail_when=_fail_merge)
    p2 = _ScriptedProvider("p2", model="m2")
    manager = _make_manager([p1, p2])
    result = await _summarize(manager, _FakeClient(_conversation(24)), 24)

    assert result.success is True
    assert result.message == "FINAL"
    chunks = result.data["chunks"]
    assert chunks > 1
    map_calls = [c for p in (p1, p2) for c in _map_calls(p)]
    assert len(map_calls) == chunks
    all_calls = [c for p in (p1, p2) for c in p.calls]
    merge_calls = [c for c in all_calls if c["kind"] == "merge"]
    assert len(merge_calls) == 2
    assert {c["provider"] for c in merge_calls} == {"p1", "p2"}
    assert max(c["ended"] for c in map_calls) <= min(
        c["started"] for c in merge_calls
    ), "completed chunk processing must finish before synthesis starts"
    assert result.data.get("synthesis_status") == "ok"
    assert result.data.get("partial") is False


@pytest.mark.asyncio
async def test_synthesis_respects_full_model_budget_and_reduces_hierarchically(caplog):
    def _map(messages, payload):
        return "SUMMARY" + "x" * 1200

    p1 = _ScriptedProvider("p1", model="m1", map_reply=_map)
    manager = _make_manager([p1])
    caplog.set_level(logging.INFO, logger="backend.services.history_ai_service")
    result = await _summarize(manager, _FakeClient(_conversation(16)), 16)

    assert result.success is True
    assert result.message == "FINAL"
    merges = [c for c in p1.calls if c["kind"] == "merge"]
    assert len(merges) > 1
    safe_input = history_ai_service._model_safe_input_tokens(
        {"context_limit": 2560}, operation=history_ai_service.SUMMARIZE,
    )
    model = history_ai_service._ContextModel(
        provider="p1", model="m1", source="primary", context_limit=2560,
        safe_input_tokens=safe_input, average_latency_s=0.0, requests=0,
        success_rate=1.0,
    )
    for call in merges:
        payload_tokens = history_ai_service._estimate_tokens(call["payload"])
        system_tokens = history_ai_service._estimate_tokens(call["system"]) + 1
        budget = history_ai_service._model_synthesis_payload_tokens(
            model, system=call["system"],
        )
        assert payload_tokens <= budget
        assert (
            payload_tokens + system_tokens
            + history_ai_service.LARGE_CONTEXT_SUMMARY_OUTPUT_RESERVE_TOKENS
        ) <= 2560
    logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "AI_LARGE_CONTEXT_SYNTHESIS" in logs
    assert "stage=hierarchical_groups" in logs
    assert "estimated_output_tokens=" in logs


@pytest.mark.asyncio
async def test_synthesis_context_length_error_reduces_group_and_never_repeats_oversized(caplog):
    failed = {"tokens": 0}

    def _too_long_merge(p, model, kind, payload, index):
        if kind != "merge":
            return False
        tokens = history_ai_service._estimate_tokens(payload)
        if not failed["tokens"] and tokens > 300:
            failed["tokens"] = tokens
            return {
                "failure_type": "request", "http_status": 400,
                "error": "input length exceeds maximum context length",
            }
        return False

    p1 = _ScriptedProvider(
        "p1", model="m1", map_reply="S" * 700, fail_when=_too_long_merge,
    )
    manager = _make_manager([p1])
    caplog.set_level(logging.INFO, logger="backend.services.history_ai_service")
    result = await _summarize(manager, _FakeClient(_conversation(8)), 8)

    assert result.success is True
    assert result.message == "FINAL"
    assert failed["tokens"] > 300
    merges = [c for c in p1.calls if c["kind"] == "merge"]
    assert len(merges) >= 3
    later_tokens = [
        history_ai_service._estimate_tokens(c["payload"]) for c in merges[1:]
    ]
    assert max(later_tokens) < failed["tokens"]
    assert any(
        "AI_LARGE_CONTEXT_SPLIT" in rec.getMessage() for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_multiple_provider_429_during_synthesis_waits_bounded_and_recovers(
    monkeypatch, caplog,
):
    # The manager's own brief-rate-limit sleep is disabled so this test proves
    # the synthesis queue's bounded cooldown wait and reassignment.
    monkeypatch.setattr(
        "backend.ai.providers.manager.manager._RATE_LIMIT_MAX_WAIT_SECONDS", 0.0,
    )
    flags = {"p1": False, "p2": False}

    def _rate_limit_merge(p, model, kind, payload, index):
        if kind == "merge" and p.name in flags and not flags[p.name]:
            flags[p.name] = True
            return {
                "failure_type": "rate_limited", "http_status": 429,
                "retry_after": 0.05, "error": "429 rate limit exceeded",
            }
        return False

    p1 = _ScriptedProvider("p1", model="m1", fail_when=_rate_limit_merge)
    p2 = _ScriptedProvider("p2", model="m2", fail_when=_rate_limit_merge)
    manager = _make_manager([p1, p2])
    caplog.set_level(logging.INFO, logger="backend.services.history_ai_service")
    loop = asyncio.get_running_loop()
    started = loop.time()
    result = await _summarize(manager, _FakeClient(_conversation(24)), 24)
    elapsed = loop.time() - started

    assert result.success is True
    assert result.message == "FINAL"
    merges = [c for p in (p1, p2) for c in p.calls if c["kind"] == "merge"]
    assert len(merges) >= 3
    assert {c["provider"] for c in merges} == {"p1", "p2"}
    assert elapsed >= 0.03
    logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "AI_LARGE_CONTEXT_WAIT" in logs
    assert "cooldown_s=" in logs
    assert result.data.get("synthesis_status") == "ok"


@pytest.mark.asyncio
async def test_hierarchical_reduction_reuses_completed_groups_and_reassigns_failed():
    def _map(messages, payload):
        ids = _ids_in(payload)
        return f"SUM{ids[0]:02d}" + "x" * 1200

    failed = {"done": False}

    def _fail_p2_merge(p, model, kind, payload, index):
        if p.name == "p2" and kind == "merge" and not failed["done"]:
            failed["done"] = True
            return {
                "failure_type": "rate_limited", "http_status": 429,
                "retry_after": 60, "error": "429 rate limit exceeded",
            }
        return False

    p1 = _ScriptedProvider("p1", model="m1", map_reply=_map, merge_reply="RESULT")
    p2 = _ScriptedProvider(
        "p2", model="m2", map_reply=_map, merge_reply="RESULT",
        fail_when=_fail_p2_merge,
    )
    manager = _make_manager([p1, p2])
    result = await _summarize(manager, _FakeClient(_conversation(24)), 24)

    assert result.success is True
    assert result.message == "RESULT"
    chunks = result.data["chunks"]
    assert chunks > 1
    map_calls = [c for p in (p1, p2) for c in _map_calls(p)]
    assert len(map_calls) == chunks
    merge_calls = [c for p in (p1, p2) for c in p.calls if c["kind"] == "merge"]
    assert max(c["ended"] for c in map_calls) <= min(
        c["started"] for c in merge_calls
    )
    marker_counts: dict[str, int] = {}
    for call in merge_calls:
        for marker in re.findall(r"SUM\d{2}", call["payload"]):
            marker_counts[marker] = marker_counts.get(marker, 0) + 1
    assert len(marker_counts) == chunks
    assert 2 in marker_counts.values(), marker_counts
    assert 1 in marker_counts.values(), marker_counts


@pytest.mark.asyncio
async def test_synthesis_no_progress_terminates_and_returns_labeled_partial(caplog):
    def _map(messages, payload):
        ids = _ids_in(payload)
        return f"S{ids[0]:02d}" + "S" * 2980

    p1 = _ScriptedProvider(
        "p1", model="m1", map_reply=_map, merge_reply="Z" * 3000,
    )
    manager = _make_manager([p1])
    caplog.set_level(logging.INFO, logger="backend.services.history_ai_service")
    result = await _summarize(manager, _FakeClient(_conversation(8)), 8)

    assert result.success is True
    assert result.data["partial"] is True
    assert result.data["synthesis_status"] == "partial"
    assert result.data["synthesis_error"] == "no_progress"
    assert "Partial summary" in result.message
    assert "final merge" in result.message
    positions = sorted(
        (marker, result.message.index(marker))
        for marker in set(re.findall(r"S\d{2}", result.message))
    )
    by_position = [marker for marker, _pos in sorted(positions, key=lambda item: item[1])]
    assert by_position == sorted(by_position)
    assert len(_map_calls(p1)) == result.data["chunks"]
    merges = [c for c in p1.calls if c["kind"] == "merge"]
    assert 0 < len(merges) <= history_ai_service.LARGE_CONTEXT_MAX_SYNTHESIS_CALLS
    logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "AI_LARGE_CONTEXT_PARTIAL" in logs
    trace_lines = [
        rec.getMessage() for rec in caplog.records
        if "AI_LARGE_CONTEXT_TRACE" in rec.getMessage()
    ]
    assert trace_lines
    assert "outcome=partial" in trace_lines[-1]
    assert "synthesis_status=partial" in trace_lines[-1]


@pytest.mark.asyncio
async def test_fallback_disabled_and_untested_models_excluded_from_synthesis():
    p1 = _ScriptedProvider("p1", model="m1", map_reply="S" * 1200)
    p2 = _ScriptedProvider("p2", model="m2", map_reply="S" * 1200)
    untested = _ScriptedProvider("p3", model="m3", map_reply="S" * 1200)
    manager = _make_manager(
        [p1, p2, untested],
        candidates={"p1": ["m1"], "p2": ["m2"]},
        active="p1",
    )
    manager.apply_fallback_settings({"enabled": False})
    result = await _summarize(manager, _FakeClient(_conversation(16)), 16)

    assert result.success is True
    assert result.message == "FINAL"
    assert p2.calls == [] and untested.calls == []
    merges = [c for c in p1.calls if c["kind"] == "merge"]
    assert len(merges) >= 2
    assert len(_map_calls(p1)) == result.data["chunks"]


@pytest.mark.asyncio
async def test_partial_summary_is_chronological_labeled_and_keeps_chunks(caplog):
    def _map(messages, payload):
        ids = _ids_in(payload)
        return "SUM" + ",".join(str(mid) for mid in ids)

    def _fail_merges(p, model, kind, payload, index):
        if kind == "merge":
            return {
                "failure_type": "auth", "http_status": 401,
                "error": "invalid api key",
            }
        return False

    p1 = _ScriptedProvider("p1", model="m1", map_reply=_map, fail_when=_fail_merges)
    p2 = _ScriptedProvider("p2", model="m2", map_reply=_map, fail_when=_fail_merges)
    manager = _make_manager([p1, p2])
    caplog.set_level(logging.INFO, logger="backend.services.history_ai_service")
    result = await _summarize(manager, _FakeClient(_conversation(24)), 24)

    assert result.success is True
    assert result.data["partial"] is True
    assert result.data["synthesis_status"] == "partial"
    assert result.data["synthesis_error"] == "auth"
    assert "Partial summary" in result.message
    assert "final merge" in result.message
    chunks = result.data["chunks"]
    assert chunks > 1
    map_calls = [c for p in (p1, p2) for c in _map_calls(p)]
    assert len(map_calls) == chunks
    merge_calls = [c for p in (p1, p2) for c in p.calls if c["kind"] == "merge"]
    assert len(merge_calls) == 2
    assert max(c["ended"] for c in map_calls) <= min(
        c["started"] for c in merge_calls
    ), "synthesis failure must never restart chunk processing"
    sums = re.findall(r"SUM[\d,]+", result.message)
    assert len(sums) == chunks
    first_ids = [int(item[3:].split(",")[0]) for item in sums]
    assert first_ids == sorted(first_ids)
    assert any(
        "AI_LARGE_CONTEXT_PARTIAL" in rec.getMessage() for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_small_request_stays_on_existing_single_call_path(caplog):
    p1 = _ScriptedProvider("p1", model="m1")
    manager = _make_manager([p1])
    caplog.set_level(logging.INFO, logger="backend.services.history_ai_service")
    result = await _summarize(manager, _FakeClient(_conversation(3, size=20)), 3)

    assert result.success is True
    assert len(p1.calls) == 1
    assert p1.calls[0]["kind"] == "map"
    assert result.data.get("large_context") is None
    assert "AI_LARGE_CONTEXT" not in "\n".join(
        rec.getMessage() for rec in caplog.records
    )


@pytest.mark.asyncio
async def test_partial_summary_and_confirmed_delivery_keep_separate_status(
    monkeypatch, caplog,
):
    from backend.bot.handlers import ai_unified
    from backend.ai.tools.delivery import DeliveryResult

    class _Engine:
        provider_manager = MagicMock()

        async def execute(self, request, status_callback=None):
            return EngineResult(
                success=True, provider="test", model="m", latency=0.01,
                response="Partial summary: final merge failed",
                metadata={
                    "provider_call_count": 1, "retry_count": 0,
                    "tool_call_count": 1, "finish_state": "text",
                    "request_id": request.request_id,
                    "tool_results": [{
                        "tool_name": "summarize_history",
                        "success": True,
                        "message": "Partial summary: final merge failed",
                        "data": {"partial": True, "synthesis_status": "partial"},
                    }],
                },
            )

    monkeypatch.setattr(ai_unified, "_get_engine", lambda: _Engine())
    monkeypatch.setattr(ai_unified, "_restore_config", AsyncMock())
    monkeypatch.setattr(ai_unified, "_load_telegram_chat_context", AsyncMock(return_value=None))
    deliver = AsyncMock(return_value=DeliveryResult(True, 1, 1))
    monkeypatch.setattr("backend.ai.tools.delivery.deliver_response", deliver)
    caplog.set_level(logging.INFO)

    event = MagicMock()
    event.chat_id = -100
    event.message.id = 5
    event.edit = AsyncMock()
    event.reply = AsyncMock()
    await ai_unified._execute_ai(event, OWNER, "summarize", "Nova", "UTC")
    snapshot = ai_latency.recent(1)[0]
    meta = snapshot["meta"]

    assert meta["provider_success"] is True
    assert meta["delivery_confirmed"] is True
    assert meta["delivery_outcome"] == "confirmed"
    assert meta["synthesis_status"] == "partial"
    assert meta["partial_summary"] is True
    delivery_lines = [
        rec.getMessage() for rec in caplog.records
        if "stage=telegram_response" in rec.getMessage()
    ]
    assert delivery_lines
    assert "delivery_confirmed=True" in delivery_lines[-1]
    assert "synthesis_status=partial" in delivery_lines[-1]
