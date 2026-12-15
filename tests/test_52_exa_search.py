"""
Exa Search provider — focused regression tests for the web_search capability.

Covers:
1.  Factory/discovery registration + EXA_API_KEY auto-detection / absence
2.  Endpoint, POST method, x-api-key + Content-Type headers, bounded payload
3.  Result normalization (title/url/content/publication metadata) + bounds
4.  Empty results, malformed envelopes, junk entries
5.  400/401/402/403/429/5xx, timeout and network failures, distinct categories
6.  Permanent billing/auth failures are latched (no repeated requests)
7.  Manager classification uses the existing health tracker (disable/cooldown)
8.  Secret hygiene and the unchanged web_search tool contract
"""
from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from backend.helper import symbols as sym

FAKE_KEY = "exa-fake-test-key-000"


# ── helpers ──


def _provider(api_key=FAKE_KEY, base_url="https://api.exa.ai"):
    from backend.ai.providers.base.config import ProviderConfig
    from backend.ai.providers.exa_search import ExaSearchProvider

    cfg = ProviderConfig(
        provider_name="exa",
        base_url=base_url,
        api_key=api_key,
        enabled=True,
        timeout=5,
    )
    return ExaSearchProvider(cfg)


def _response(status_code=200, json_data=None, headers=None):
    resp = MagicMock()
    resp.status_code = status_code
    if isinstance(json_data, (dict, list)):
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("no json")
    resp.headers = headers or {}
    return resp


def _mock_client(resp=None, exc=None):
    client = AsyncMock()
    if exc is not None:
        client.post.side_effect = exc
    else:
        client.post.return_value = resp
    return client


def _call(client, ctor):
    args, kwargs = client.post.call_args
    url = args[0] if args else kwargs.get("url")
    return url, kwargs.get("json") or {}, (ctor.call_args.kwargs or {}).get("headers")


def _sample_result(**overrides):
    item = {
        "id": "doc-1",
        "title": "Example story",
        "url": "https://example.com/a",
        "publishedDate": "2026-12-01T00:00:00.000Z",
        "author": "Someone",
        "highlights": ["First relevant excerpt.", "Second excerpt.", "Third."],
        "score": 0.9,
    }
    item.update(overrides)
    return item


# ── 1. Registration & discovery ──


class TestRegistration:
    def test_factory_maps_and_defaults(self):
        from backend.ai.providers.exa_search import ExaSearchProvider
        from backend.ai.providers.factory import (
            _ENV_KEY_MAP,
            _PROVIDER_CLASSES,
            ProviderFactory,
        )

        assert _PROVIDER_CLASSES["exa"] is ExaSearchProvider
        assert _ENV_KEY_MAP["exa"] == ["EXA_API_KEY"]
        assert "exa" in ProviderFactory.available_providers()
        cfg = ProviderFactory.create_provider("exa").config
        assert cfg.base_url == "https://api.exa.ai"

    def test_capability_identity(self):
        p = _provider()
        assert p.name == "exa"
        assert p.display_name == "Exa Search"
        assert p.CAPABILITY_KIND == "web_search"
        caps = p.capabilities.as_dict()
        assert caps["supports_web_search"] is True
        assert not any(
            caps[k] for k in
            ("supports_streaming", "supports_tools", "supports_images")
        )

    def test_auto_detection_registers_with_key(self, monkeypatch):
        from backend.ai.providers.factory import ProviderFactory

        monkeypatch.delenv("EXA_API_KEY", raising=False)
        with patch.dict("os.environ", {"EXA_API_KEY": FAKE_KEY}):
            registry = ProviderFactory.create_registry()
        assert registry.has("exa")
        assert registry.get("exa").config.api_key == FAKE_KEY

    def test_missing_or_empty_key_leaves_provider_unregistered(self, monkeypatch):
        from backend.ai.providers.factory import ProviderFactory

        for val in (None, "", "   "):
            monkeypatch.delenv("EXA_API_KEY", raising=False)
            if val is not None:
                monkeypatch.setenv("EXA_API_KEY", val)
            registry = ProviderFactory.create_registry()
            assert not registry.has("exa"), repr(val)

    def test_ai_provider_env_cannot_activate_search(self, monkeypatch):
        from backend.ai.providers.factory import ProviderFactory

        with patch.dict("os.environ",
                        {"EXA_API_KEY": FAKE_KEY, "AI_PROVIDER": "exa"}):
            registry = ProviderFactory.create_registry()
        assert registry.active_name != "exa"
        assert registry.get_active().CAPABILITY_KIND == "chat"

    def test_health_reports_configured_vs_verified(self):
        p = _provider()
        assert p.health()["configured"] is True
        assert p.health()["healthy"] is False
        p._last_success_monotonic = 123.0
        assert p.health()["healthy"] is True
        assert _provider(api_key="").health()["configured"] is False

    def test_registry_metadata_exposes_capability_kind(self):
        from backend.ai.providers.registry.registry import ProviderRegistry

        registry = ProviderRegistry()
        registry.register(_provider())
        entry = next(m for m in registry.list_metadata() if m["name"] == "exa")
        assert entry["capability_kind"] == "web_search"
        assert entry["capabilities"]["supports_web_search"] is True

    def test_discovery_reports_exa_availability(self, monkeypatch):
        import asyncio

        from backend.ai import discovery

        monkeypatch.delenv("EXA_API_KEY", raising=False)
        with patch.dict("os.environ", {"EXA_API_KEY": FAKE_KEY}):
            results = asyncio.run(discovery.discover_providers(force_refresh=True))
        exa = next(r for r in results if r.name == "exa")
        assert exa.capability_kind == "web_search"
        assert exa.status == "available"
        assert FAKE_KEY not in repr([r.__dict__ for r in results])

        monkeypatch.delenv("EXA_API_KEY", raising=False)
        results = asyncio.run(discovery.discover_providers(force_refresh=True))
        exa = next(r for r in results if r.name == "exa")
        assert exa.status == "not_configured"


# ── 2–5. HTTP contract, normalization, failure categories ──


class TestSearchHTTP:
    @pytest.mark.asyncio
    async def test_endpoint_method_headers_payload(self):
        p = _provider()
        client = _mock_client(_response(200, {"results": []}))
        with patch("backend.ai.providers.exa_search.httpx.AsyncClient",
                   return_value=client) as ctor:
            await p.search("latest ai news")
        url, payload, headers = _call(client, ctor)
        assert url == "https://api.exa.ai/search"
        assert payload["query"] == "latest ai news"
        assert payload["numResults"] == 10
        assert payload["type"] == "auto"
        assert payload["contents"]["highlights"]["highlightsPerUrl"] == 2
        assert headers["x-api-key"] == FAKE_KEY
        assert headers["Content-Type"] == "application/json"

    @pytest.mark.asyncio
    async def test_count_domains_and_freshness_bounded(self):
        p = _provider()
        client = _mock_client(_response(200, {"results": []}))
        domains = [f"d{i}.com" for i in range(30)]
        with patch("backend.ai.providers.exa_search.httpx.AsyncClient",
                   return_value=client) as ctor:
            await p.search("q", count="999", freshness="week",
                           include_domains=[" Example.COM ", ""] + domains)
        _, payload, _ = _call(client, ctor)
        assert payload["numResults"] == 100
        assert len(payload["includeDomains"]) == 20
        assert payload["includeDomains"][0] == "Example.COM"
        assert payload["startPublishedDate"].endswith("Z")

        await p.search("q", count=0, freshness="fortnight", include_domains="no")
        _, payload, _ = _call(client, ctor)
        assert payload["numResults"] == 10
        assert "startPublishedDate" not in payload
        assert "includeDomains" not in payload

    @pytest.mark.asyncio
    async def test_results_normalized_with_publication_metadata(self):
        p = _provider()
        client = _mock_client(_response(200, {
            "results": [_sample_result()],
            "requestId": "req-1",
            "searchTime": 42,
        }))
        with patch("backend.ai.providers.exa_search.httpx.AsyncClient",
                   return_value=client):
            result = await p.search("q")

        assert result["success"] is True and result["error"] == ""
        assert result["metadata"]["request_id"] == "req-1"
        assert isinstance(result["metadata"]["latency"], float)
        item = result["results"][0]
        assert item["kind"] == "web"
        assert item["title"] == "Example story"
        assert item["url"] == "https://example.com/a"
        assert item["description"] == "First relevant excerpt."
        assert item["snippets"] == ["Second excerpt.", "Third."]
        assert item["page_age"] == "2026-12-01T00:00:00.000Z"
        for unknown in ("id", "score", "author"):
            assert unknown not in item

    @pytest.mark.asyncio
    async def test_content_is_bounded(self):
        p = _provider()
        huge = "x" * 5000
        client = _mock_client(_response(200, {"results": [_sample_result(
            highlights=[huge, huge, huge, huge],
        )]}))
        with patch("backend.ai.providers.exa_search.httpx.AsyncClient",
                   return_value=client):
            result = await p.search("q")
        item = result["results"][0]
        assert len(item["description"]) <= 400
        assert len(item["snippets"]) <= 2
        assert all(len(s) <= 400 for s in item["snippets"])

    @pytest.mark.asyncio
    async def test_empty_and_junk_results_are_honest(self):
        p = _provider()
        for data in ({}, {"results": None}, {"results": []},
                     {"results": ["junk", {}, {"title": ""}]}):
            client = _mock_client(_response(200, data))
            with patch("backend.ai.providers.exa_search.httpx.AsyncClient",
                       return_value=client):
                result = await p.search("q")
            assert result["success"] is True
            assert result["results"] == []

    @pytest.mark.asyncio
    async def test_malformed_envelopes_fail_safe(self):
        p = _provider()
        client = _mock_client(_response(200, "not-json"))
        with patch("backend.ai.providers.exa_search.httpx.AsyncClient",
                   return_value=client):
            assert (await p.search("q"))["metadata"]["failure_type"] == "malformed"
        p2 = _provider()
        client = _mock_client(_response(200, [1, 2, 3]))
        with patch("backend.ai.providers.exa_search.httpx.AsyncClient",
                   return_value=client):
            assert (await p2.search("q"))["metadata"]["failure_type"] == "malformed"

    @pytest.mark.asyncio
    async def test_status_mapping_is_distinct(self):
        cases = {
            400: "request",
            401: "auth",
            402: "billing",
            403: "auth",
            500: "server",
            503: "server",
        }
        for status, expected in cases.items():
            p = _provider()
            client = _mock_client(_response(status, {"error": "x"}))
            with patch("backend.ai.providers.exa_search.httpx.AsyncClient",
                       return_value=client):
                r = await p.search("q")
            assert r["success"] is False, status
            assert r["metadata"]["failure_type"] == expected, status
            assert str(status) in r["error"]

    @pytest.mark.asyncio
    async def test_rate_limit_preserves_retry_after_only_when_present(self):
        p = _provider()
        client = _mock_client(_response(429, {}, headers={"retry-after": "7"}))
        with patch("backend.ai.providers.exa_search.httpx.AsyncClient",
                   return_value=client):
            r = await p.search("q")
        assert r["metadata"]["failure_type"] == "rate_limited"
        assert r["metadata"]["retry_after"] == 7.0

        p2 = _provider()
        client = _mock_client(_response(429, {}))
        with patch("backend.ai.providers.exa_search.httpx.AsyncClient",
                   return_value=client):
            r = await p2.search("q")
        assert "retry_after" not in r["metadata"]

    @pytest.mark.asyncio
    async def test_timeout_and_network_errors(self):
        p = _provider()
        with patch("backend.ai.providers.exa_search.httpx.AsyncClient",
                   return_value=_mock_client(exc=httpx.TimeoutException("t"))):
            assert (await p.search("q"))["metadata"]["failure_type"] == "timeout"
        p2 = _provider()
        with patch("backend.ai.providers.exa_search.httpx.AsyncClient",
                   return_value=_mock_client(exc=httpx.ConnectError("c"))):
            assert (await p2.search("q"))["metadata"]["failure_type"] == "network"

    @pytest.mark.asyncio
    async def test_empty_query_and_missing_key_never_call_network(self):
        p = _provider()
        client = _mock_client(_response(200, {}))
        with patch("backend.ai.providers.exa_search.httpx.AsyncClient",
                   return_value=client):
            r = await p.search("   ")
        assert r["metadata"]["failure_type"] == "request"

        p2 = _provider(api_key="   ")
        with patch("backend.ai.providers.exa_search.httpx.AsyncClient") as ctor:
            r = await p2.search("q")
        assert r["metadata"]["failure_type"] == "auth"
        assert "EXA_API_KEY" in r["error"]
        ctor.assert_not_called()


# ── 6. Permanent billing/auth failures are never repeated ──


class TestPermanentFailures:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status,failure_type", [(402, "billing"), (401, "auth")])
    async def test_latched_failure_spends_exactly_one_request(self, status, failure_type):
        p = _provider()
        client = _mock_client(_response(status, {"error": "no"}))
        with patch("backend.ai.providers.exa_search.httpx.AsyncClient",
                   return_value=client):
            first = await p.search("q")
            second = await p.search("q")
        assert first["metadata"]["failure_type"] == failure_type
        assert second["metadata"]["failure_type"] == failure_type
        assert second["error"] == first["error"]
        assert client.post.await_count == 1
        assert p.health()["healthy"] is False
        assert p.health()["configured"] is True
        assert p.health()["reason"] == first["error"]

    @pytest.mark.asyncio
    async def test_manager_disables_billing_and_does_not_call_provider_again(self):
        p = _provider()
        billing = {
            "success": False, "query": "q", "results": [],
            "metadata": {"failure_type": "billing", "http_status": 402},
            "error": "payment required",
        }
        calls = 0

        async def fake_search(query, **kwargs):
            nonlocal calls
            calls += 1
            return dict(billing)

        p.search = fake_search
        from backend.ai.providers.manager.manager import ProviderManager
        from backend.ai.providers.registry.registry import ProviderRegistry

        registry = ProviderRegistry()
        registry.register(p)
        manager = ProviderManager(registry)

        first = await manager.web_search("q")
        assert first["success"] is False
        assert manager._health.is_available("exa") is False
        second = await manager.web_search("q")
        assert second["success"] is False
        assert "unavailable" in second["error"].lower()
        assert calls == 1

    @pytest.mark.asyncio
    async def test_success_and_rate_limit_keep_existing_tracker(self):
        p = _provider()
        ok = {"success": True, "query": "q", "results": [], "metadata": {}}
        p.search = AsyncMock(return_value=dict(ok))
        from backend.ai.providers.manager.manager import ProviderManager
        from backend.ai.providers.registry.registry import ProviderRegistry

        registry = ProviderRegistry()
        registry.register(p)
        manager = ProviderManager(registry)
        assert (await manager.web_search("q"))["success"] is True
        assert manager._health.consecutive_successes("exa") == 1

        p2 = _provider()

        async def limited(query, **kwargs):
            return {"success": False, "query": query, "results": [],
                    "metadata": {"failure_type": "rate_limited",
                                 "retry_after": 120.0},
                    "error": "rate limited"}

        p2.search = limited
        registry2 = ProviderRegistry()
        registry2.register(p2)
        manager2 = ProviderManager(registry2)
        await manager2.web_search("q")
        assert not manager2._health.is_available("exa")

    def test_api_key_never_in_logs_or_results(self, caplog):
        with caplog.at_level(logging.DEBUG, logger="backend.ai.providers.exa_search"):
            p = _provider()
            assert FAKE_KEY not in str(p.health())
            assert FAKE_KEY not in str(p.capabilities.as_dict())
            assert FAKE_KEY not in str(p._error_result("q", "boom", "auth"))
        assert FAKE_KEY not in caplog.text

    def test_no_telegram_access_from_provider(self):
        import inspect

        from backend.ai.providers import exa_search as mod

        src = inspect.getsource(mod).lower()
        for forbidden in ("telethon", "send_message", "forward_messages"):
            assert forbidden not in src, forbidden


# ── 7. The unchanged web_search tool contract ──


class TestWebSearchContract:
    @pytest.mark.asyncio
    async def test_tool_registration_and_argument_forwarding(self):
        from backend.ai.tools.context import ToolContext
        from backend.ai.tools.registry import create_default_registry

        registry = create_default_registry(ToolContext(
            telegram=MagicMock(), owner_id=1, tz_str="UTC"))
        tool = registry.get("web_search")
        schemas = [s["name"] for s in registry.list_schemas()]
        assert schemas.count("web_search") == 1
        assert set(tool.parameters) == {"query", "count", "freshness", "include_domains"}

        assert (await tool.execute(None, {})).success is False

        fake_engine = SimpleNamespace(provider_manager=SimpleNamespace(
            web_search=AsyncMock(return_value={
                "success": True, "query": "ai news",
                "results": [{"kind": "web", "title": "T",
                             "url": "https://e.x", "description": "d"}],
                "metadata": {}, "error": "",
            }),
        ))
        with patch("backend.ai.engine.engine.get_engine",
                   return_value=fake_engine):
            result = await tool.execute(
                None, {"query": "ai news", "count": 5, "freshness": "week"})
        _, kwargs = fake_engine.provider_manager.web_search.await_args
        assert kwargs["count"] == 5 and kwargs["freshness"] == "week"
        assert "https://e.x" in result.message
        assert result.data["top_url"] == "https://e.x"
        assert result.data["top_title"] == "T"

    def test_service_formats_sources_honestly(self):
        from backend.services import web_search_service as svc

        formatted = svc._format_results({
            "query": "q",
            "results": [
                {"kind": "web", "title": "A", "url": "https://a",
                 "description": "da"},
                {"kind": "web", "title": "B", "url": "https://b",
                 "page_age": "2026-12-01"},
            ],
            "metadata": {"latency": 0.42},
        })
        assert f'Web results for "q"' in formatted
        assert "[web] A" in formatted and "https://a" in formatted
        assert "Published: 2026-12-01" in formatted
        assert "cite sources" in formatted
        assert "No results found." in svc._format_results(
            {"query": "zzz", "results": [], "metadata": {}})

    @pytest.mark.asyncio
    async def test_runtime_reports_unavailable_without_search_provider(self):
        from backend.ai.providers.manager.manager import ProviderManager
        from backend.ai.tools.context import ToolContext
        from backend.ai.tools.websearch import WebSearchTool

        context = ToolContext(
            telegram=None, owner_id=1, tz_str="UTC",
            extra={"provider_manager": ProviderManager()},
        )
        result = await WebSearchTool(context).execute(context, {"query": "current"})
        assert result.success is False
        assert "unavailable" in result.message.lower()
        assert sym.STATE_FAILED  # glyph sourced from the shared registry
