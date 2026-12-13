"""
ExaSearchProvider — Exa Search API adapter (retrieval, not chat).

This is NOT an LLM provider: it never generates text. It queries

    POST https://api.exa.ai/search        (header: x-api-key)

and returns normalized structured results that the existing AI pipeline
reasons over via the ToolRegistry/ToolExecutor path.

Normalized result shape (the only contract callers see):

    {
        "success":  bool,
        "query":    str,
        "results": [
            {
                "kind":        "web",
                "title":       str,          # when provided
                "url":         str,          # when provided
                "description": str,          # when provided
                "snippets":    [str, ...],   # when provided
                "page_age":    str,          # publishedDate, when provided
            }, ... 
        ],
        "metadata": {"request_id", "latency"},   # passthrough
        "error":    str,      # "" on success; category-honest on failure
        "failure_type"/"http_status"/"retry_after" live in metadata so the
        ProviderManager can reuse its normal failure classification.
    }

Missing response fields are omitted/empty — nothing is fabricated.
The API key is read from ProviderConfig only and NEVER appears in logs,
errors, metadata, or telemetry.

A confirmed billing (HTTP 402) or authentication (HTTP 401/403) failure is
latched on the instance: every later call returns that same failure WITHOUT
a network request. The ProviderManager also disables the provider through its
own health tracker, so the two circuits agree.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from backend.ai.providers.base.capabilities import ProviderCapabilities
from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.base.contract import (
    NOT_IMPLEMENTED,
    BaseProvider,
    ProviderResponse,
)
from backend.ai.providers.base.defaults import get_provider_default
from backend.observability import egress_attribution as egress

logger = logging.getLogger(__name__)

_SEARCH_ENDPOINT = "/search"
_MAX_COUNT = 100
_DEFAULT_COUNT = 10
_MAX_DOMAINS = 20
# Request-side bounds: highlights are the only page content we ask for, and
# every returned excerpt is bounded again at normalization time.
_HIGHLIGHTS_PER_URL = 2
_HIGHLIGHT_SENTENCES = 2
_MAX_DESCRIPTION = 400
_MAX_SNIPPETS = 2
_MAX_SNIPPET_CHARS = 400
_FRESHNESS_DAYS = {"day": 1, "week": 7, "month": 30, "year": 365}
_PERMANENT_STATUSES = {401: "auth", 402: "billing", 403: "auth"}


class ExaSearchProvider(BaseProvider):
    """Web-search capability backed by the Exa Search API."""

    PROVIDER_NAME = "exa"
    PROVIDER_VERSION = "1.0.0"
    CAPABILITY_KIND = "web_search"

    def __init__(self, config: ProviderConfig | None = None) -> None:
        if config is None:
            config = get_provider_default("exa")
        super().__init__(config)
        self._http_client: httpx.AsyncClient | None = None
        # A successful search is the ONLY proof of operational availability;
        # a configured key alone is reported as configured-but-unverified.
        self._last_success_monotonic: float | None = None
        # A confirmed billing/auth failure is terminal until the process (or
        # this instance) is reconfigured: never spend another request on it.
        self._permanent_failure: dict[str, Any] | None = None

    # ── Capability identity ──

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(supports_web_search=True)

    @property
    def display_name(self) -> str:
        return "Exa Search"

    # ── Lifecycle ──

    def initialize(self) -> None:
        pass

    def shutdown(self) -> None:
        self._http_client = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                timeout=self._config.timeout or 30,
                headers={
                    "x-api-key": self._config.api_key,
                    "Content-Type": "application/json",
                },
                **egress.async_client_kwargs("ai_provider", "exa"),
            )
        return self._http_client

    # ── Health ──

    def health(self) -> dict[str, Any]:
        if not self._config.api_key or not self._config.api_key.strip():
            return {
                "healthy": False,
                "provider": self.name,
                "kind": self.CAPABILITY_KIND,
                "configured": False,
                "enabled": bool(self._config.enabled),
                "reason": "no API key",
            }
        if self._permanent_failure is not None:
            return {
                "healthy": False,
                "provider": self.name,
                "kind": self.CAPABILITY_KIND,
                "configured": True,
                "enabled": bool(self._config.enabled),
                "reason": str(self._permanent_failure.get("error") or "permanent failure"),
            }
        verified = self._last_success_monotonic is not None
        return {
            "healthy": verified and bool(self._config.enabled),
            "provider": self.name,
            "kind": self.CAPABILITY_KIND,
            "configured": True,
            "enabled": bool(self._config.enabled),
            # Honest wording: key present ≠ proven working.
            "reason": "" if verified else "configured — not verified yet",
        }

    # ── Non-LLM surface: chat is intentionally not supported ──

    async def chat(self, messages: list[dict[str, Any]], **kwargs: Any) -> ProviderResponse:
        return ProviderResponse(
            text=NOT_IMPLEMENTED,
            provider_name=self.name,
            success=False,
            metadata={
                "reason": "web-search capability, not a chat provider",
                "failure_type": "request",
            },
        )

    def count_tokens(self, text: str) -> int:
        return max(1, len(text or "") // 4)

    # ── Search ──

    async def search(self, query: str, **kwargs: Any) -> dict[str, Any]:
        query = (query or "").strip()
        if not query:
            return self._error_result(query or "", "empty query", "request")
        if not self._config.api_key or not self._config.api_key.strip():
            return self._error_result(
                query, "search is not configured (EXA_API_KEY is missing)", "auth",
            )
        if self._permanent_failure is not None:
            return self._error_result(
                query,
                str(self._permanent_failure["error"]),
                str(self._permanent_failure["failure_type"]),
                http_status=self._permanent_failure.get("http_status"),
            )

        payload = self._build_payload(query, kwargs)
        url = f"{self._config.base_url.rstrip('/')}{_SEARCH_ENDPOINT}"
        client = await self._get_client()
        started = time.perf_counter()
        try:
            resp = await client.post(url, json=payload)
        except httpx.TimeoutException:
            logger.warning("%s: search timed out for %d-char query", self.name, len(query))
            return self._error_result(query, "request timed out", "timeout")
        except httpx.HTTPError as exc:
            # exc message may contain the URL/host — never credentials.
            logger.warning("%s: network failure during search: %s", self.name, type(exc).__name__)
            return self._error_result(query, f"network failure ({type(exc).__name__})", "network")

        latency = time.perf_counter() - started

        permanent = _PERMANENT_STATUSES.get(resp.status_code)
        if permanent is not None:
            return self._permanent_error(query, resp.status_code, permanent)

        if resp.status_code == 429:
            try:
                retry_after = max(0.0, float(resp.headers.get("retry-after", "0")))
            except (TypeError, ValueError):
                retry_after = 0.0
            meta = {"failure_type": "rate_limited", "http_status": 429}
            if retry_after:
                meta["retry_after"] = retry_after
            result = self._error_result(query, "rate limited", "rate_limited")
            result["metadata"].update(meta)
            return result
        if resp.status_code == 400:
            return self._error_result(
                query, "invalid search request (HTTP 400)", "request", http_status=400,
            )
        if resp.status_code >= 500:
            return self._error_result(
                query, f"provider error (HTTP {resp.status_code})",
                "server", http_status=resp.status_code,
            )
        if resp.status_code != 200:
            return self._error_result(
                query, f"unexpected HTTP {resp.status_code}",
                "request", http_status=resp.status_code,
            )

        try:
            data = resp.json()
        except ValueError:
            return self._error_result(query, "malformed JSON response", "malformed")

        if not isinstance(data, dict):
            return self._error_result(query, "malformed response envelope", "malformed")

        results = self._normalize_results(data.get("results"))

        out_meta: dict[str, Any] = {"latency": round(latency, 3)}
        request_id = data.get("requestId")
        if isinstance(request_id, str) and request_id.strip():
            out_meta["request_id"] = request_id.strip()

        self._last_success_monotonic = time.monotonic()
        logger.info(
            "%s: search ok (%d results, %.2fs)", self.name, len(results), latency,
        )
        return {
            "success": True,
            "query": query,
            "results": results,
            "metadata": out_meta,
            "error": "",
        }

    # ── Request building ──

    @staticmethod
    def _build_payload(query: str, kwargs: dict[str, Any]) -> dict[str, Any]:
        try:
            count = int(kwargs.get("count") or _DEFAULT_COUNT)
        except (TypeError, ValueError):
            count = _DEFAULT_COUNT
        count = max(1, min(_MAX_COUNT, count))

        payload: dict[str, Any] = {
            "query": query,
            "type": "auto",
            "numResults": count,
            "contents": {
                "highlights": {
                    "numSentences": _HIGHLIGHT_SENTENCES,
                    "highlightsPerUrl": _HIGHLIGHTS_PER_URL,
                },
            },
        }

        domains = kwargs.get("include_domains")
        if isinstance(domains, (list, tuple, set)):
            cleaned = [str(d).strip() for d in domains if str(d).strip()]
            if cleaned:
                payload["includeDomains"] = cleaned[:_MAX_DOMAINS]

        freshness = str(kwargs.get("freshness") or "").strip()
        days = _FRESHNESS_DAYS.get(freshness)
        if days:
            payload["startPublishedDate"] = _iso_since_days(days)
        return payload

    # ── Normalization ──

    @classmethod
    def _normalize_results(cls, raw: Any) -> list[dict[str, Any]]:
        if not isinstance(raw, list):
            return []
        results: list[dict[str, Any]] = []
        for entry in raw:
            item = cls._normalize_entry(entry)
            if item:
                results.append(item)
        return results

    @classmethod
    def _normalize_entry(cls, entry: Any) -> dict[str, Any] | None:
        if not isinstance(entry, dict):
            return None
        item: dict[str, Any] = {"kind": "web"}
        title = _clean_text(entry.get("title"))
        url = _clean_text(entry.get("url"))
        if title:
            item["title"] = title[:_MAX_DESCRIPTION]
        if url:
            item["url"] = url
        if not title and not url:
            return None

        highlights = _clean_list(entry.get("highlights"))
        if highlights:
            item["description"] = highlights[0]
            rest = highlights[1:_MAX_SNIPPETS + 1]
            if rest:
                item["snippets"] = rest
        elif (text := _clean_text(entry.get("text"))):
            item["description"] = text[:_MAX_DESCRIPTION]

        published = _clean_text(entry.get("publishedDate"))
        if published:
            item["page_age"] = published[:_MAX_DESCRIPTION]
        return item

    # ── Failure helpers ──

    def _permanent_error(self, query: str, status: int, failure_type: str) -> dict[str, Any]:
        if failure_type == "billing":
            error = "payment required — search credits or budget are exhausted (HTTP 402)"
        else:
            error = f"unauthorized (HTTP {status})"
        self._permanent_failure = {
            "failure_type": failure_type,
            "http_status": status,
            "error": error,
        }
        logger.warning(
            "%s: permanent %s failure (HTTP %d) — provider disabled, no retry",
            self.name, failure_type, status,
        )
        return self._error_result(query, error, failure_type, http_status=status)

    @staticmethod
    def _error_result(query: str, error: str, failure_type: str,
                      http_status: int | None = None) -> dict[str, Any]:
        meta: dict[str, Any] = {"failure_type": failure_type}
        if http_status is not None:
            meta["http_status"] = http_status
        return {
            "success": False,
            "query": query,
            "results": [],
            "metadata": meta,
            "error": error,
        }


def _clean_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())


def _clean_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    cleaned = [_clean_text(item)[:_MAX_SNIPPET_CHARS] for item in value]
    return [item for item in cleaned if item][: _MAX_SNIPPETS + 1]


def _iso_since_days(days: int) -> str:
    since = datetime.now(timezone.utc) - timedelta(days=days)
    return since.strftime("%Y-%m-%dT%H:%M:%S.000Z")
