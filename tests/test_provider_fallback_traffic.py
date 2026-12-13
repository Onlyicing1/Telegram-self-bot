"""Provider fallback traffic: no repeated sends to models that cannot serve.

Regression coverage for the live Render evidence: one AI request fanned out
over Groq models rejecting tool calling and over models whose token-per-minute
budget the request already exceeded, plus Cohere model-not-found answers.

Every assertion is about what the REAL ``ProviderManager`` did — which
(provider, model) pairs were asked, in what order, and how many times.
"""
from __future__ import annotations

import asyncio
from typing import Any

import pytest

from backend.ai.providers.base.capabilities import ProviderCapabilities
from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.base.contract import BaseProvider, ProviderResponse
from backend.ai.providers.manager import manager as manager_module
from backend.ai.providers.manager.health import (
    ProviderHealthState,
    is_tool_capability_rejection,
    request_exceeds_rate_limit,
)
from backend.ai.providers.manager.manager import ProviderManager
from backend.ai.providers.openai_compat import OpenAICompatProvider

TOOLS = [{"type": "function", "function": {"name": "save", "parameters": {}}}]

TOOL_REJECTION = (
    "API error (400): tool calling is not supported for this model"
)


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, bool]] = []

    def record(self, provider: str, model: str, needs_tools: bool) -> None:
        self.calls.append((provider, model, needs_tools))


class _ModelProvider(BaseProvider):
    """Scripted provider: one queued response per call, real model plumbing."""

    def __init__(
        self,
        name: str,
        responses: list[ProviderResponse] | None = None,
        model: str = "",
        recorder: _Recorder | None = None,
    ) -> None:
        super().__init__(
            ProviderConfig(provider_name=name, enabled=True, default_model=model)
        )
        self._name = name
        self._responses = list(responses or [])
        self._recorder = recorder
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            supports_tools=True, supports_function_call=True, supports_json=True,
        )

    async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> ProviderResponse:
        model = str(kwargs.get("model") or self._config.default_model or "")
        self.calls += 1
        if self._recorder is not None:
            self._recorder.record(self._name, model, bool(kwargs.get("tools")))
        await asyncio.sleep(0)
        if self._responses:
            return self._responses.pop(0)
        return ProviderResponse(text="ok", provider_name=self._name, success=True)

    def initialize(self) -> None:
        return None

    def shutdown(self) -> None:
        return None

    def count_tokens(self, text: str) -> int:
        return max(1, len(text) // 4)

    def health(self) -> dict[str, Any]:
        return {"healthy": True}


def _ok(text: str = "ok") -> ProviderResponse:
    return ProviderResponse(text=text, provider_name="", success=True)


def _fail(text: str = "failed", **meta: Any) -> ProviderResponse:
    return ProviderResponse(text=text, provider_name="", success=False, metadata=meta)


def _tool_rejection() -> ProviderResponse:
    return _fail(
        TOOL_REJECTION,
        http_status=400,
        failure_type="request",
        provider_error_message="tool calling is not supported for this model",
        provider_error_type="invalid_request_error",
    )


def _tpm_exceeded(requested: int = 19868, limit: int = 8000, model: str = "m1") -> ProviderResponse:
    message = (
        f"Rate limit reached for model `{model}` in organization `org_1` on "
        f"tokens per minute (TPM): Limit {limit}, Used {requested}, "
        f"Requested {requested}."
    )
    return _fail(
        f"Rate limited. {message}",
        http_status=429,
        failure_type="rate_limited",
        retry_after=30,
        provider_error_message=message,
        model=model,
    )


@pytest.fixture(autouse=True)
def _no_retry_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(manager_module, "_RETRY_BACKOFF_SECONDS", 0.0)


def _manager(*providers: BaseProvider) -> ProviderManager:
    pm = ProviderManager()
    for provider in providers:
        pm.register_provider(provider)
    pm.switch_provider(providers[0].name)
    return pm


# ── Evidence helpers ──


def test_only_a_real_tool_capability_rejection_counts():
    assert is_tool_capability_rejection(
        {"provider_error_message": "tools are not supported by this model"}
    )
    assert is_tool_capability_rejection(
        {"provider_error_message": "Parallel tool calls are not supported"}, 
    ) is False
    assert is_tool_capability_rejection(
        {"provider_error_message": "invalid max_tokens value"}
    ) is False
    # A contradictory tool_choice is a request bug, not a missing capability.
    assert is_tool_capability_rejection(
        {"provider_error_message": "Tool choice is none, but model called a tool"}
    ) is False


def test_only_a_request_larger_than_the_token_budget_counts():
    over = {
        "provider_error_message": (
            "Rate limit reached for model `m1` on tokens per minute (TPM): "
            "Limit 8,000, Used 19,868, Requested 19,868."
        )
    }
    assert request_exceeds_rate_limit(over) is True

    window_used = {
        "provider_error_message": (
            "Rate limit reached for model `m1` on tokens per minute (TPM): "
            "Limit 6,000, Used 6,000, Requested 2,256."
        )
    }
    assert request_exceeds_rate_limit(window_used) is False

    rpm = {"provider_error_message": "Limit 30, Used 30, Requested 1."}
    assert request_exceeds_rate_limit(rpm) is False
    assert request_exceeds_rate_limit({}) is False


# ── Tool-calling capability ──


@pytest.mark.asyncio
async def test_tool_rejecting_model_is_skipped_on_the_next_request():
    recorder = _Recorder()
    p = _ModelProvider("p", [_tool_rejection(), _ok()], model="m1", recorder=recorder)
    pm = _manager(p)
    pm.set_model_candidates("p", ["m2"])

    first = await pm.chat([{"role": "user", "content": "hi"}], tools=TOOLS)
    assert first.success is True
    assert [model for _, model, _ in recorder.calls] == ["m1", "m2"]
    assert pm._model_tool_incompatible("p", "m1") is True
    # The provider keeps its state: the rejection was one model's.
    assert pm._health.state("p") == ProviderHealthState.HEALTHY

    recorder.calls.clear()
    second = await pm.chat([{"role": "user", "content": "again"}], tools=TOOLS)
    assert second.success is True
    assert [model for _, model, _ in recorder.calls] == ["m2"], (
        "a model proved unable to take tools must not receive the request again"
    )


@pytest.mark.asyncio
async def test_tool_rejecting_model_stays_available_for_plain_chat():
    recorder = _Recorder()
    p = _ModelProvider("p", [_tool_rejection(), _ok()], model="m1", recorder=recorder)
    pm = _manager(p)
    pm.set_model_candidates("p", ["m2"])

    await pm.chat([{"role": "user", "content": "hi"}], tools=TOOLS)
    assert pm._model_tool_incompatible("p", "m1") is True

    recorder.calls.clear()
    response = await pm.chat([{"role": "user", "content": "no tools needed"}])
    assert response.success is True
    assert [model for _, model, _ in recorder.calls] == ["m1"]
    assert recorder.calls[0][2] is False


@pytest.mark.asyncio
async def test_plain_request_failure_does_not_blacklist_the_model():
    recorder = _Recorder()
    p = _ModelProvider(
        "p",
        [
            _fail(
                "API error (400): invalid max_tokens",
                http_status=400,
                failure_type="request",
                provider_error_message="invalid max_tokens",
            ),
            _ok(),
        ],
        model="m1",
        recorder=recorder,
    )
    pm = _manager(p)
    pm.set_model_candidates("p", ["m2"])

    await pm.chat([{"role": "user", "content": "hi"}], tools=TOOLS)

    assert pm._model_tool_incompatible("p", "m1") is False
    assert pm._model_unavailable("p", "m1") is False


@pytest.mark.asyncio
async def test_tool_capability_memory_is_bounded(monkeypatch):
    pm = ProviderManager()
    monkeypatch.setattr(manager_module, "_TOOL_INCOMPATIBLE_MAX", 8)
    for index in range(40):
        pm._mark_tool_incompatible("p", f"m{index}")
    assert len(pm._tool_incompatible_models) <= 8


# ── Retired / unavailable model ids ──


def test_provider_400_naming_a_missing_model_is_a_model_lookup_error():
    provider = OpenAICompatProvider(
        ProviderConfig(
            provider_name="cohere", enabled=True,
            base_url="https://api.cohere.com/compatibility/v1",
        )
    )
    assert provider._failure_type_for(
        400, {"message": "model `command-r` not found", "code": "", "type": ""}
    ) == "model_not_found"
    assert provider._failure_type_for(
        422, {"message": "The model has been deprecated", "code": "", "type": ""}
    ) == "model_not_found"
    assert provider._failure_type_for(
        400, {"message": "invalid tool schema", "code": "", "type": ""}
    ) == "request"


# ── Token-per-minute size evidence ──


@pytest.mark.asyncio
async def test_request_larger_than_the_token_budget_stops_same_provider_fan_out():
    recorder = _Recorder()
    p = _ModelProvider("p", [_tpm_exceeded()], model="m1", recorder=recorder)
    backup = _ModelProvider("backup", [_ok()], model="b1", recorder=recorder)
    pm = _manager(p, backup)
    pm._fallback_chain = ["backup"]
    pm.set_model_candidates("p", ["m2", "m3"])

    response = await pm.chat([{"role": "user", "content": "big"}], tools=TOOLS)

    assert response.success is True
    assert (response.metadata or {}).get("fallback_to") == "backup"
    assert [call for call in recorder.calls] == [("p", "m1", True), ("backup", "b1", True)]
    # The pair cannot take this request; the provider itself is not punished.
    assert pm._model_unavailable("p", "m1") is True
    assert pm._health.state("p") == ProviderHealthState.HEALTHY
    matrix = response.metadata.get("provider_matrix", [])
    skipped = [m for m in matrix if m.get("reason") == "request_exceeds_provider_limit"]
    assert {m["model"] for m in skipped} == {"m2", "m3"}


@pytest.mark.asyncio
async def test_a_later_call_probes_one_sibling_then_stops_again():
    """The exact pair is never re-sent; at most ONE sibling is re-probed."""
    recorder = _Recorder()
    p = _ModelProvider(
        "p", [_tpm_exceeded(), _tpm_exceeded(model="m2")], model="m1", recorder=recorder,
    )
    backup = _ModelProvider("backup", [_ok(), _ok()], model="b1", recorder=recorder)
    pm = _manager(p, backup)
    pm._fallback_chain = ["backup"]
    pm.set_model_candidates("p", ["m2", "m3"])

    await pm.chat([{"role": "user", "content": "big"}], tools=TOOLS)
    recorder.calls.clear()
    second = await pm.chat([{"role": "user", "content": "big again"}], tools=TOOLS)

    assert second.success is True
    assert [call for call in recorder.calls] == [
        ("p", "m2", True), ("backup", "b1", True),
    ], "the proved pair is skipped and the sibling fan-out stops at one attempt"
    assert pm._model_unavailable("p", "m1") is True
    assert pm._model_unavailable("p", "m2") is True


@pytest.mark.asyncio
async def test_exhausted_token_window_still_tries_sibling_models():
    """``requested <= limit`` is a window problem, not a size problem."""
    recorder = _Recorder()
    p = _ModelProvider(
        "p",
        [_tpm_exceeded(requested=6000, limit=6000), _ok()],
        model="m1",
        recorder=recorder,
    )
    pm = _manager(p)
    pm.set_model_candidates("p", ["m2"])

    response = await pm.chat([{"role": "user", "content": "hi"}], tools=TOOLS)

    assert response.success is True
    assert [model for _, model, _ in recorder.calls] == ["m1", "m2"]
    assert pm._health.state("p") == ProviderHealthState.HEALTHY


@pytest.mark.asyncio
async def test_http_413_marks_only_the_pair_and_keeps_siblings_eligible():
    """A context-window rejection is not a token-per-minute budget."""
    recorder = _Recorder()
    p = _ModelProvider(
        "p",
        [
            _fail(
                "API error (413): maximum context length is 8192 tokens",
                http_status=413,
                failure_type="request",
            ),
            _ok(),
        ],
        model="small-context",
        recorder=recorder,
    )
    pm = _manager(p)
    pm.set_model_candidates("p", ["large-context"])

    response = await pm.chat([{"role": "user", "content": "big"}], tools=TOOLS)

    assert response.success is True
    assert [model for _, model, _ in recorder.calls] == ["small-context", "large-context"]
    assert pm._model_unavailable("p", "small-context") is True
    assert pm._model_unavailable("p", "large-context") is False
    assert pm._health.state("p") == ProviderHealthState.HEALTHY


# ── Bounded execution ──


@pytest.mark.asyncio
async def test_repeated_rejections_do_not_produce_an_infinite_fallback_loop():
    recorder = _Recorder()
    p = _ModelProvider(
        "p",
        [_tool_rejection() for _ in range(5)],
        model="m0",
        recorder=recorder,
    )
    pm = _manager(p)
    pm.set_model_candidates("p", [f"m{i}" for i in range(1, 5)])

    first = await pm.chat([{"role": "user", "content": "hi"}], tools=TOOLS)
    assert first.success is False
    assert len(recorder.calls) == 5, "one attempt per model, then an honest failure"

    recorder.calls.clear()
    second = await pm.chat([{"role": "user", "content": "hi again"}], tools=TOOLS)
    assert second.success is False
    assert recorder.calls == [], "no incompatible model is contacted again"


@pytest.mark.asyncio
async def test_compatible_fallback_still_serves_after_a_rejection():
    recorder = _Recorder()
    bad = _ModelProvider("bad", [_tool_rejection()], model="m1", recorder=recorder)
    good = _ModelProvider("good", [_ok()], model="g1", recorder=recorder)
    pm = _manager(bad, good)
    pm._fallback_chain = ["good"]

    response = await pm.chat([{"role": "user", "content": "hi"}], tools=TOOLS)

    assert response.success is True
    assert response.metadata.get("fallback_to") == "good"
    assert response.metadata.get("fallback") is True
    assert [call for call in recorder.calls] == [("bad", "m1", True), ("good", "g1", True)]


@pytest.mark.asyncio
async def test_transient_failure_retry_and_cooldown_are_unchanged():
    recorder = _Recorder()
    p = _ModelProvider(
        "p",
        [_fail("boom", failure_type="server", http_status=500), _ok()],
        model="m1",
        recorder=recorder,
    )
    pm = _manager(p)

    response = await pm.chat([{"role": "user", "content": "hi"}], tools=TOOLS)

    assert response.success is True
    assert [model for _, model, _ in recorder.calls] == ["m1", "m1"]
    assert response.metadata.get("ai_retry_count") == 1
    assert pm._health.state("p") == ProviderHealthState.HEALTHY
