"""
Regression tests for the AI request latency instrumentation.

They pin the contract that matters for a usable latency report:

  * every stage of a request is timed monotonically and correlated by ONE id;
  * success, failure, timeout and skipped stages stay distinguishable;
  * provider retries and individual tool executions are visible;
  * no message text, prompt, payload or credential can reach the log line;
  * instrumentation never changes what the pipeline returns.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.ai import latency as ai_latency
from backend.ai.engine.result import EngineResult
from backend.ai.providers.base.capabilities import ProviderCapabilities
from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.base.contract import BaseProvider, ProviderResponse
from backend.ai.providers.manager.manager import ProviderManager
from backend.ai.session.request import AIRequest
from backend.ai.tools.base import PermissionLevel, ToolResult
from backend.ai.tools.context import ToolContext
from backend.ai.tools.executor import ToolExecutor
from backend.ai.tools.registry import ToolRegistry


@pytest.fixture(autouse=True)
def _clean_latency_state():
    ai_latency.reset_for_tests()
    yield
    ai_latency.reset_for_tests()


class _FakeProvider(BaseProvider):
    def __init__(self, name: str = "test", responses: list[ProviderResponse] | None = None,
                 error: BaseException | None = None) -> None:
        super().__init__(ProviderConfig(provider_name=name, enabled=True, default_model="m"))
        self._name = name
        self._responses = list(responses or [])
        self._error = error
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(supports_tools=True, supports_function_call=True)

    async def chat(self, messages, **kwargs):
        self.calls += 1
        if self._error is not None:
            raise self._error
        if self._responses:
            return self._responses.pop(0)
        return ProviderResponse(text="answer", provider_name=self._name, success=True)

    def initialize(self) -> None:
        return None

    def shutdown(self) -> None:
        return None

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    def health(self) -> dict[str, Any]:
        return {"healthy": True}


def _make_dispatcher(provider: _FakeProvider):
    from backend.ai.engine.dispatcher import Dispatcher
    from backend.ai.engine.hooks import NOOP_HOOKS
    from backend.ai.engine.metrics import EngineMetrics

    pm = ProviderManager()
    pm.register_provider(provider)
    pm.switch_provider(provider.name)
    pm._fallback_chain = []

    mock_conv = MagicMock()
    mock_sess = MagicMock()
    mock_sess.session_id = "s"
    mock_sess.owner_id = 123
    mock_sess.active_provider = provider.name
    mock_conv.get_session.return_value = mock_sess
    mock_conv.restore_history = AsyncMock(return_value=2)
    mock_conv.get_history.return_value = []

    mock_pb = MagicMock()
    pp = MagicMock()
    pp.system_prompt = "sys"
    pp.runtime_context = ""
    pp.conversation_context = ""
    pp.tool_context = ""
    pp.user_input = "hello"
    pp.estimated_tokens.estimated_input_tokens = 50
    pp.estimated_tokens.prompt_size_chars = 100
    mock_pb.build.return_value = pp

    dispatcher = Dispatcher(
        mock_conv, mock_pb, pm, NOOP_HOOKS, EngineMetrics(),
    )
    return dispatcher, provider


def _request(request_id: str = "lat-1") -> AIRequest:
    return AIRequest(
        session_id="s1", message_id=1, owner_id=123,
        user_message="hello", chat_id=456, request_id=request_id,
    )


def _stage_names(snapshot: dict[str, Any]) -> list[str]:
    return [name for name, _ms, _outcome in ai_latency.iter_stages(snapshot)]


def _stage(snapshot: dict[str, Any], name: str, index: int = -1) -> dict[str, Any]:
    matches = [item for item in snapshot.get("stages", []) if item.get("name") == name]
    return matches[index] if matches else {}


# ── The shared trace ──


@pytest.mark.asyncio
async def test_stage_timing_and_correlation_propagation():
    trace = ai_latency.begin("corr-1")
    async with ai_latency.stage("telegram_context"):
        await asyncio.sleep(0.02)
    with ai_latency.stage("prompt_build"):
        await asyncio.sleep(0)
    assert ai_latency.current() is trace

    snapshot = ai_latency.finish(trace, outcome="success")

    assert snapshot["id"] == "corr-1"
    assert snapshot["outcome"] == "success"
    assert snapshot["total_ms"] > 0
    names = _stage_names(snapshot)
    assert names == ["telegram_context", "prompt_build"]
    assert _stage(snapshot, "telegram_context")["duration_ms"] >= 15
    assert _stage(snapshot, "telegram_context")["outcome"] == "ok"
    assert ai_latency.current() is None
    # No identifying data is part of the trace at all.
    assert "owner" not in snapshot
    assert "owner_id" not in snapshot["meta"]


@pytest.mark.asyncio
async def test_failures_timeouts_and_cancellation_are_distinguishable():
    trace = ai_latency.begin("corr-2")

    with pytest.raises(ValueError):
        with ai_latency.stage("provider_request"):
            raise ValueError("boom")

    with pytest.raises(asyncio.TimeoutError):
        async with ai_latency.stage("telegram_context"):
            raise asyncio.TimeoutError()

    with pytest.raises(asyncio.CancelledError):
        async with ai_latency.stage("ai_engine"):
            raise asyncio.CancelledError()

    snapshot = ai_latency.finish(trace, outcome="failed")

    outcomes = {
        name: outcome for name, _ms, outcome in ai_latency.iter_stages(snapshot)
    }
    assert outcomes == {
        "provider_request": "failed",
        "telegram_context": "timeout",
        "ai_engine": "cancelled",
    }


def test_skipped_stage_is_recorded_explicitly():
    trace = ai_latency.begin("corr-3")
    ai_latency.mark_skipped("telegram_delivery", "silent_delete")
    snapshot = ai_latency.finish(trace, outcome="success")

    stage = _stage(snapshot, "telegram_delivery")
    assert stage["outcome"] == "skipped"
    assert stage["duration_ms"] == 0.0
    assert stage["meta"] == {"reason": "silent_delete"}
    assert snapshot["skipped_stages"] == 1


def test_trace_is_bounded():
    trace = ai_latency.begin("corr-4")
    for index in range(ai_latency.MAX_STAGES + 10):
        ai_latency.record_stage("provider_request", 1.0)
    snapshot = ai_latency.finish(trace, outcome="success")

    assert len(snapshot["stages"]) == ai_latency.MAX_STAGES
    assert snapshot["dropped_stages"] == 10


def test_database_time_is_aggregated_on_the_trace():
    trace = ai_latency.begin("corr-5")
    ai_latency.note_db(12.5)
    ai_latency.note_db(7.5, failed=True)
    snapshot = ai_latency.finish(trace, outcome="success")

    assert snapshot["meta"]["db_calls"] == 2
    assert snapshot["meta"]["db_ms"] == pytest.approx(20.0)
    assert snapshot["meta"]["db_failures"] == 1


def test_summary_reports_p50_and_p95():
    for index in range(5):
        trace = ai_latency.begin(f"corr-{index}")
        with ai_latency.stage("provider_request"):
            pass
        ai_latency.finish(trace, outcome="success")

    report = ai_latency.summary()
    assert report["requests"] == 5
    assert report["outcomes"] == {"success": 5}
    assert report["total_ms"]["p50"] <= report["total_ms"]["p95"]
    assert report["stages"]["provider_request"]["count"] == 5


def test_structured_log_line_is_aggregatable(caplog):
    caplog.set_level(logging.INFO, logger="backend.ai.latency")
    trace = ai_latency.begin("corr-log")
    ai_latency.record_stage(
        "provider_request", 42.0, "ok", call="initial", attempt=1,
        failure_type=None,
    )
    ai_latency.set_meta(provider="gemini", provider_calls=1)
    ai_latency.finish(trace, outcome="success")

    line = "\n".join(record.getMessage() for record in caplog.records)
    assert "AI_LATENCY_TRACE id=corr-log" in line
    assert "outcome=success" in line
    assert "total_ms=" in line
    assert "provider_request:42.0:ok(attempt=1,call=initial)" in line
    assert "provider=gemini" in line
    # No owner id (or any other identity) reaches the structured line.
    assert "owner" not in line
    # An absent fact never renders as "key=None".
    assert "None" not in line


def test_logging_is_privacy_safe(caplog):
    caplog.set_level(logging.DEBUG)
    trace = ai_latency.begin("corr-private")
    with ai_latency.stage(
        "provider_request",
        provider="top secret provider name",
        tool="ok_tool",
        prompt="my private message",
    ):
        pass
    trace.record_stage("telegram_context", 1.0, "ok", unknown_key="private chat text")
    ai_latency.set_meta(provider="p", token="sk-secret-token", label="hello world")
    snapshot = ai_latency.finish(trace, outcome="success")

    logged = "\n".join(record.getMessage() for record in caplog.records)
    for forbidden in (
        "top secret provider name",
        "my private message",
        "private chat text",
        "sk-secret-token",
        "hello world",
    ):
        assert forbidden not in logged
    # The allow-listed token still reaches the trace.
    assert "tool=ok_tool" in logged
    # Dropped keys are not silently accepted into the snapshot either.
    assert "prompt" not in snapshot["stages"][0]["meta"]
    assert "unknown_key" not in snapshot["stages"][1]["meta"]
    assert "token" not in snapshot["meta"]


# ── Dispatcher stages ──


@pytest.mark.asyncio
async def test_dispatcher_records_successful_request_stages():
    provider = _FakeProvider("test", [
        ProviderResponse(text="hello there", provider_name="test", success=True,
                         metadata={"finish_reason": "stop"}),
    ])
    dispatcher, _ = _make_dispatcher(provider)

    trace = ai_latency.begin("lat-1")
    result = await dispatcher.dispatch(_request())
    snapshot = ai_latency.finish(trace, outcome="success")

    assert result.success is True
    assert result.response == "hello there"
    assert snapshot["id"] == "lat-1"
    names = _stage_names(snapshot)
    for expected in (
        "ai_history_restore", "context_build", "prompt_build",
        "provider_request", "conversation_update",
    ):
        assert expected in names
    assert _stage(snapshot, "ai_history_restore")["meta"]["count"] == 2
    provider_stage = _stage(snapshot, "provider_request", index=0)
    assert provider_stage["outcome"] == "ok"
    assert provider_stage["meta"]["call"] == "initial"
    assert provider_stage["duration_ms"] >= 0


@pytest.mark.asyncio
async def test_dispatcher_records_failed_request():
    # Two failing attempts: the mesh retries a transient failure once, and this
    # test needs a request that really ends failed.
    provider = _FakeProvider("test", [
        ProviderResponse(text="upstream failed", provider_name="test", success=False,
                         metadata={"failure_type": "server"}),
        ProviderResponse(text="upstream failed", provider_name="test", success=False,
                         metadata={"failure_type": "server"}),
    ])
    dispatcher, _ = _make_dispatcher(provider)

    trace = ai_latency.begin("lat-fail")
    result = await dispatcher.dispatch(_request("lat-fail"))
    snapshot = ai_latency.finish(trace, outcome="failed")

    assert result.success is False
    stage = _stage(snapshot, "provider_request")
    assert stage["outcome"] == "failed"
    assert stage["meta"].get("failure_type")


@pytest.mark.asyncio
async def test_provider_timeout_is_labeled_timeout(monkeypatch):
    provider = _FakeProvider("test", error=asyncio.TimeoutError())
    dispatcher, _ = _make_dispatcher(provider)
    # A transport timeout surfaces through the provider mesh; patch the mesh
    # call so this test pins the dispatcher's own classification boundary.
    monkeypatch.setattr(
        ProviderManager, "chat", AsyncMock(side_effect=asyncio.TimeoutError())
    )

    trace = ai_latency.begin("lat-timeout")
    result = await dispatcher.dispatch(_request("lat-timeout"))
    snapshot = ai_latency.finish(trace, outcome="timeout")

    assert result.success is False
    assert _stage(snapshot, "provider_request")["outcome"] == "timeout"


@pytest.mark.asyncio
async def test_provider_retry_is_a_separate_stage():
    provider = _FakeProvider("test", [
        ProviderResponse(text="", provider_name="test", success=True,
                         metadata={"finish_reason": "stop"}),
        ProviderResponse(text="recovered", provider_name="test", success=True,
                         metadata={"finish_reason": "stop"}),
    ])
    dispatcher, _ = _make_dispatcher(provider)

    trace = ai_latency.begin("lat-retry")
    result = await dispatcher.dispatch(_request("lat-retry"))
    snapshot = ai_latency.finish(trace, outcome="success")

    assert result.success is True
    assert result.response == "recovered"
    calls = [
        stage["meta"].get("call")
        for stage in snapshot["stages"]
        if stage["name"] == "provider_request"
    ]
    # A conversational answer can still spend one structured-action recovery
    # round; the retry itself stays its own, distinctly labelled, stage.
    assert calls[:2] == ["initial", "empty_retry"]


@pytest.mark.asyncio
async def test_instrumentation_does_not_change_the_result():
    response = ProviderResponse(text="same answer", provider_name="test", success=True,
                                usage={"prompt_tokens": 10, "completion_tokens": 5,
                                       "total_tokens": 15},
                                metadata={"finish_reason": "stop"})
    dispatcher, provider = _make_dispatcher(_FakeProvider("test", [response]))

    result_without = await dispatcher.dispatch(_request("lat-plain"))

    dispatcher2, provider2 = _make_dispatcher(
        _FakeProvider("test", [ProviderResponse(text="same answer", provider_name="test",
                                                success=True,
                                                usage={"prompt_tokens": 10,
                                                       "completion_tokens": 5,
                                                       "total_tokens": 15},
                                                metadata={"finish_reason": "stop"})])
    )
    trace = ai_latency.begin("lat-traced")
    result_with = await dispatcher2.dispatch(_request("lat-traced"))
    ai_latency.finish(trace, outcome="success")

    assert result_with.success == result_without.success
    assert result_with.response == result_without.response
    assert result_with.total_tokens == result_without.total_tokens
    assert provider.calls == provider2.calls


# ── Tool execution ──


class _DemoTool:
    name = "demo_tool"
    description = "demo"
    parameters = {"type": "object", "properties": {}}
    permission_level = PermissionLevel.READ_ONLY
    safe = True
    return_type = "text"
    long_running = False
    timeout_seconds = 0.5

    def __init__(self, *, fail: bool = False, delay: float = 0.0) -> None:
        self.fail = fail
        self.delay = delay

    async def execute(self, context, arguments):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail:
            raise RuntimeError("tool broke")
        return ToolResult(success=True, message="ok")


def _tool_executor(tool: _DemoTool) -> ToolExecutor:
    registry = ToolRegistry()
    registry.register(tool)
    ctx = ToolContext(telegram=None, owner_id=1, tz_str="UTC")
    return ToolExecutor(registry, ctx)


@pytest.mark.asyncio
async def test_individual_tool_duration_is_recorded():
    executor = _tool_executor(_DemoTool(delay=0.02))
    trace = ai_latency.begin("lat-tool")

    results = await executor.execute_calls([{"name": "demo_tool", "arguments": {}}])
    snapshot = ai_latency.finish(trace, outcome="success")

    assert results[0].success is True
    stage = _stage(snapshot, "tool_execution")
    assert stage["outcome"] == "ok"
    assert stage["duration_ms"] >= 15
    assert stage["meta"]["tool"] == "demo_tool"
    assert stage["meta"]["round"] == 1


@pytest.mark.asyncio
async def test_tool_failure_and_timeout_are_distinguishable():
    failing = _tool_executor(_DemoTool(fail=True))
    trace = ai_latency.begin("lat-tool-fail")
    await failing.execute_calls([{"name": "demo_tool", "arguments": {}}])
    snapshot_failed = ai_latency.finish(trace, outcome="failed")

    slow_tool = _DemoTool(delay=0.05)
    slow_tool.timeout_seconds = 0.001
    timing_out = _tool_executor(slow_tool)
    trace2 = ai_latency.begin("lat-tool-timeout")
    await timing_out.execute_calls([{"name": "demo_tool", "arguments": {}}])
    snapshot_timeout = ai_latency.finish(trace2, outcome="failed")

    assert _stage(snapshot_failed, "tool_execution")["outcome"] == "failed"
    assert _stage(snapshot_timeout, "tool_execution")["outcome"] == "timeout"


# ── Handler-level delivery and receipt ──


@pytest.mark.asyncio
async def test_handler_records_receipt_engine_and_delivery(monkeypatch):
    from backend.bot.handlers import ai_unified
    from backend.ai.tools.delivery import DeliveryResult

    class _Engine:
        provider_manager = MagicMock()

        async def execute(self, request, status_callback=None):
            await asyncio.sleep(0.01)
            return EngineResult(
                success=True, provider="test", model="m", latency=0.01,
                response="hi there",
                metadata={"provider_call_count": 1, "retry_count": 0,
                          "tool_call_count": 0, "finish_state": "text",
                          "request_id": request.request_id},
            )

    monkeypatch.setattr(ai_unified, "_get_engine", lambda: _Engine())
    monkeypatch.setattr(ai_unified, "_restore_config", AsyncMock())
    monkeypatch.setattr(ai_unified, "_load_telegram_chat_context", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "backend.ai.tools.delivery.deliver_response",
        AsyncMock(return_value=DeliveryResult(True, 1, 1)),
    )

    event = MagicMock()
    event.chat_id = -100
    event.message.id = 5
    event.edit = AsyncMock()

    ai_latency.begin_update()
    await ai_unified._execute_ai(event, 123, "hello", "Nova", "UTC")

    snapshot = ai_latency.recent(1)[0]
    names = _stage_names(snapshot)
    for expected in (
        "telegram_update", "config_load", "telegram_context",
        "ai_engine", "telegram_delivery",
    ):
        assert expected in names
    assert snapshot["outcome"] == "success"
    assert snapshot["meta"]["provider"] == "test"
    assert _stage(snapshot, "telegram_delivery")["meta"]["chunks"] == 1
    assert _stage(snapshot, "telegram_update")["outcome"] == "ok"


# ── Nesting, task boundaries and the receipt marker ──


@pytest.mark.asyncio
async def test_nested_spans_are_depth_marked_and_never_exceed_their_parent():
    trace = ai_latency.begin("corr-nested")
    async with ai_latency.stage("ai_engine"):
        await asyncio.sleep(0.01)
        async with ai_latency.stage("provider_request"):
            await asyncio.sleep(0.02)
        # A directly recorded stage is nested in the open span too.
        ai_latency.record_stage("tool_execution", 5.0)
    snapshot = ai_latency.finish(trace, outcome="success")

    outer = _stage(snapshot, "ai_engine")
    inner = _stage(snapshot, "provider_request")
    tool = _stage(snapshot, "tool_execution")

    assert "depth" not in outer["meta"]
    assert inner["meta"]["depth"] == 1
    assert tool["meta"]["depth"] == 1
    assert outer["duration_ms"] >= inner["duration_ms"]
    # The parent closes last, so it is listed after its children.
    assert _stage_names(snapshot) == [
        "provider_request", "tool_execution", "ai_engine",
    ]
    # Nesting means the durations OVERLAP: their sum is not the total.
    assert sum(
        ms for _name, ms, _outcome in ai_latency.iter_stages(snapshot)
    ) > snapshot["total_ms"]


@pytest.mark.asyncio
async def test_correlation_survives_a_child_task_boundary():
    trace = ai_latency.begin("corr-task")

    async def _child() -> None:
        await asyncio.sleep(0.01)
        ai_latency.record_stage("telegram_delivery", 1.0, chunks=1)

    await asyncio.create_task(_child())

    assert ai_latency.current() is trace
    snapshot = ai_latency.finish(trace, outcome="success")
    assert _stage(snapshot, "telegram_delivery")["meta"]["chunks"] == 1


@pytest.mark.asyncio
async def test_concurrent_requests_keep_separate_traces():
    async def _run(rid: str, provider_name: str) -> dict[str, Any]:
        dispatcher, _ = _make_dispatcher(
            _FakeProvider(provider_name, [
                ProviderResponse(text="answer", provider_name=provider_name,
                                 success=True,
                                 metadata={"finish_reason": "stop"}),
            ])
        )
        trace = ai_latency.begin(rid)
        await dispatcher.dispatch(_request(rid))
        return ai_latency.finish(trace, outcome="success")

    first, second = await asyncio.gather(_run("a", "pa"), _run("b", "pb"))

    assert first["id"] == "a"
    assert second["id"] == "b"
    assert first["meta"]["provider"] == "pa"
    assert second["meta"]["provider"] == "pb"
    for snapshot in (first, second):
        calls = [
            stage["meta"]["call"] for stage in snapshot["stages"]
            if stage["name"] == "provider_request"
        ]
        # Every provider stage of one request stayed on its own trace.
        assert calls[:1] == ["initial"]
        assert len(calls) == snapshot["meta"]["provider_calls"]


def test_receipt_marker_is_consumed_exactly_once():
    ai_latency.begin_update()
    first = ai_latency.take_update_at()

    assert first is not None
    assert ai_latency.take_update_at() is None
    assert ai_latency.pending_update_at() is None


@pytest.mark.asyncio
async def test_a_second_request_does_not_reuse_the_previous_receipt(monkeypatch):
    from backend.bot.handlers import ai_unified
    from backend.ai.tools.delivery import DeliveryResult

    class _Engine:
        provider_manager = MagicMock()

        async def execute(self, request, status_callback=None):
            return EngineResult(
                success=True, provider="test", model="m", latency=0.01,
                response="hi there",
                metadata={"provider_call_count": 1, "retry_count": 0,
                          "tool_call_count": 0, "finish_state": "text",
                          "request_id": request.request_id},
            )

    monkeypatch.setattr(ai_unified, "_get_engine", lambda: _Engine())
    monkeypatch.setattr(ai_unified, "_restore_config", AsyncMock())
    monkeypatch.setattr(ai_unified, "_load_telegram_chat_context", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "backend.ai.tools.delivery.deliver_response",
        AsyncMock(return_value=DeliveryResult(True, 1, 1)),
    )

    def _event():
        event = MagicMock()
        event.chat_id = -100
        event.message.id = 5
        event.edit = AsyncMock()
        return event

    ai_latency.begin_update()
    await ai_unified._execute_ai(_event(), 123, "hello", "Nova", "UTC")
    await ai_unified._execute_ai(_event(), 123, "again", "Nova", "UTC")

    first, second = ai_latency.recent(2)
    assert _stage(first, "telegram_update")["outcome"] == "ok"
    assert _stage(second, "telegram_update")["outcome"] == "skipped"
    assert _stage(second, "telegram_update")["meta"]["reason"] == "no_receipt_marker"


# ── Attribution details ──


@pytest.mark.asyncio
async def test_a_refused_tool_call_is_skipped_not_a_failed_execution():
    executor = ToolExecutor(
        ToolRegistry(), ToolContext(telegram=None, owner_id=1, tz_str="UTC")
    )
    trace = ai_latency.begin("lat-tool-missing")

    await executor.execute_calls([{"name": "nope", "arguments": {}}])
    snapshot = ai_latency.finish(trace, outcome="failed")

    stage = _stage(snapshot, "tool_execution")
    assert stage["outcome"] == "skipped"
    assert stage["meta"]["reason"] == "not_found"


def test_a_finished_trace_accepts_no_later_stages():
    trace = ai_latency.begin("corr-closed")
    ai_latency.finish(trace, outcome="success")

    ai_latency.record_stage("telegram_delivery", 5.0)
    ai_latency.note_db(3.0)
    snapshot = ai_latency.recent(1)[0]

    assert _stage_names(snapshot) == []
    assert "db_calls" not in snapshot["meta"]


def test_the_documented_example_is_mathematically_consistent():
    import re
    from pathlib import Path

    report = (Path(__file__).resolve().parents[1] / "IMPLEMENTATION_REPORT.md").read_text(
        encoding="utf-8"
    )
    line = next(
        item.strip() for item in report.splitlines()
        if item.strip().startswith("AI_LATENCY_TRACE id=9f3a1c7d2e40")
    )
    head, stages_text = line.split(" stages=")
    total = float(re.search(r"total_ms=([\d.]+)", head).group(1))
    count = int(re.search(r"stage_count=(\d+)", head).group(1))

    items = re.findall(r"[a-z_]+:[\d.]+:[a-z]+(?:\([^)]*\))?", stages_text)
    assert ",".join(items) == stages_text
    stages = []
    for item in items:
        match = re.match(r"([a-z_]+):([\d.]+):([a-z]+)(\(.*\))?$", item)
        assert match, item
        meta = match.group(4) or ""
        depth = re.search(r"depth=(\d)", meta)
        stages.append(
            (match.group(1), float(match.group(2)),
             int(depth.group(1)) if depth else 0)
        )

    top_level = sum(ms for _name, ms, depth in stages if depth == 0)
    nested = sum(ms for _name, ms, depth in stages if depth > 0)
    engine = next(ms for name, ms, _depth in stages if name == "ai_engine")

    assert count == len(stages)
    assert top_level == pytest.approx(total, abs=0.05)
    assert nested <= engine <= total
    assert "owner" not in head


@pytest.mark.asyncio
async def test_db_round_trip_is_attributed_across_the_thread_boundary():
    from backend.db.client import run_sync_db

    trace = ai_latency.begin("corr-db")
    result = await run_sync_db(lambda: "ok", timeout=5.0)
    snapshot = ai_latency.finish(trace, outcome="success")

    assert result == "ok"
    assert snapshot["meta"]["db_calls"] == 1
    assert snapshot["meta"]["db_ms"] >= 0.0
    assert "db_failures" not in snapshot["meta"]


@pytest.mark.asyncio
async def test_history_restore_stays_chat_scoped_inside_its_latency_span():
    """The reconciled history stage keeps the per-chat scope AND the span.

    The per-chat history fix (``0991c8c``) and the latency trace describe the
    same call. Wrapping it must not drop ``chat_id``: another chat's rows must
    never be restored, however the stage is measured.
    """
    from backend.ai.engine.dispatcher import Dispatcher
    from backend.ai.engine.hooks import NOOP_HOOKS
    from backend.ai.engine.metrics import EngineMetrics

    mock_conv = MagicMock()
    session = MagicMock()
    session.session_id = "owner-123-chat-456"
    session.owner_id = 123
    session.active_provider = "test"
    mock_conv.get_session.return_value = session
    mock_conv.restore_history = AsyncMock(return_value=3)
    mock_conv.get_history.return_value = []

    mock_pm = MagicMock()
    mock_pm.get_active_name.return_value = "test"
    mock_pm.get_active.return_value.config.model = "m"
    mock_pm.get_active.return_value.health.return_value = {"healthy": True}
    mock_pm.get_active.return_value.chat = AsyncMock(
        return_value=ProviderResponse(
            text="ok", provider_name="test", success=True, usage={}
        )
    )

    mock_pb = MagicMock()
    prompt = MagicMock()
    prompt.system_prompt = "sys"
    prompt.runtime_context = ""
    prompt.conversation_context = ""
    prompt.tool_context = ""
    prompt.user_input = "hi"
    prompt.estimated_tokens.estimated_input_tokens = 5
    prompt.estimated_tokens.prompt_size_chars = 10
    mock_pb.build.return_value = prompt

    dispatcher = Dispatcher(mock_conv, mock_pb, mock_pm, NOOP_HOOKS, EngineMetrics())

    trace = ai_latency.begin("corr-chat")
    await dispatcher.dispatch(
        AIRequest(
            session_id="s", message_id=92, owner_id=123, user_message="hi", chat_id=456
        )
    )
    snapshot = ai_latency.finish(trace, outcome="success")

    assert mock_conv.restore_history.await_args.kwargs["chat_id"] == 456
    assert mock_conv.get_session.call_args.kwargs["chat_id"] == 456
    stage = next(
        item for item in snapshot["stages"] if item["name"] == "ai_history_restore"
    )
    assert stage["meta"]["count"] == 3
    assert stage["duration_ms"] >= 0.0
    assert stage["outcome"] == "ok"
