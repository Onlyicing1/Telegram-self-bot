"""Gemini 429 without Retry-After must not resend the identical request.

Gemini used to default a missing Retry-After to 5 seconds. That value was
inside the ProviderManager's short-window rule, so one 429 became TWO identical
requests against the same exhausted quota. A missing header now yields no
retry window: the manager keeps its own cooldown and fails over instead.

The manager remains the sole retry/cooldown authority; this test uses the real
provider, the real manager, and a fake HTTP boundary only.
"""
from __future__ import annotations

import pytest

from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.gemini import GeminiProvider
from backend.ai.providers.manager.manager import ProviderManager

MESSAGES = [{"role": "user", "content": "hello"}]

_RATE_LIMIT = {
    "error": {
        "code": 429,
        "status": "RESOURCE_EXHAUSTED",
        "message": "Quota exceeded for this project",
        "details": [{"reason": "RATE_LIMIT_EXCEEDED"}],
    }
}


class _Response:
    def __init__(self, status_code: int, payload: dict, headers: dict) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers
        self.text = ""

    def json(self):
        return self._payload


class _HTTP:
    """The provider's outbound HTTP, counting every request it receives."""

    def __init__(self, status_code: int, payload: dict, headers: dict | None = None) -> None:
        self.status_code = status_code
        self.payload = payload
        self.headers = headers or {}
        self.calls = 0

    async def post(self, url, json=None, **_kwargs):
        self.calls += 1
        return _Response(self.status_code, self.payload, self.headers)


def _provider(http: _HTTP) -> GeminiProvider:
    provider = GeminiProvider(ProviderConfig(
        provider_name="gemini",
        api_key="test-key",
        enabled=True,
        default_model="gemini-2.5-flash",
    ))
    provider._http_client = http
    return provider


def _manager(provider: GeminiProvider) -> ProviderManager:
    manager = ProviderManager()
    manager.register_provider(provider)
    manager.switch_provider(provider.name)
    return manager


@pytest.mark.asyncio
async def test_a_429_without_retry_after_is_sent_exactly_once():
    http = _HTTP(429, _RATE_LIMIT, headers={})
    manager = _manager(_provider(http))

    response = await manager.chat(MESSAGES)

    assert http.calls == 1, "the identical quota-limited request was resent"
    assert response.success is False
    state = manager.reset_state("gemini")
    assert state["reason"] == "rate_limited"
    assert state["available"] is False, "a rate-limited provider must still cool down"


@pytest.mark.asyncio
async def test_the_provider_does_not_fabricate_a_retry_window():
    http = _HTTP(429, _RATE_LIMIT, headers={})
    result = await _provider(http).chat(MESSAGES)

    assert result.success is False
    assert "retry_after" not in (result.metadata or {})
    assert (result.metadata or {}).get("failure_type") == "rate_limited"


@pytest.mark.asyncio
async def test_an_explicit_retry_after_is_still_reported():
    http = _HTTP(429, _RATE_LIMIT, headers={"retry-after": "7"})
    result = await _provider(http).chat(MESSAGES)

    assert result.metadata["retry_after"] == 7
