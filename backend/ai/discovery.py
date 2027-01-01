"""
Provider Discovery — automatic ENV scanning and key validation.

This module is the single source of truth for "which providers are
available right now." It scans all supported ENV variables, validates
API keys by making a lightweight API call, and reports the status of
every supported provider.

Status values:
  - "available"    — API key detected; `validated` says whether the
                     lightweight probe confirmed it. A probe that cannot
                     complete (timeout, connection error, redirect, rate
                     limit, 5xx) is NOT proof of a bad key, so the
                     provider stays configured and selectable.
  - "detected"     — API key found in ENV but not yet validated
  - "invalid"      — the provider REJECTED the key (HTTP 401/403)
  - "not_configured" — no API key found in ENV

The discovery layer NEVER silently falls back, and it never hides a
provider merely because a probe failed: a misleading "invalid key"
classification would remove a configured provider from the provider/model
list. Only a genuine authentication rejection reports "invalid" so the
user can fix it.

Usage:
    from backend.ai.discovery import discover_providers, get_available_providers
    results = discover_providers()  # list of ProviderStatus
    available = get_available_providers()  # only validated ones

Every chat-provider probe emits exactly one ``PROVIDER_DISCOVERY_PROBE`` log
line recording the probe URL, the HTTP status (or ``none``), the resulting
classification, and the ``validated`` flag. The line is sanitized: it never
contains the API key, request headers, or a response body.
"""
from __future__ import annotations
from backend.helper import symbols as sym
from backend.observability import egress_attribution as egress

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)

_CACHE_TTL = 300  # 5 minutes
_cache: dict[str, Any] = {"timestamp": 0.0, "results": []}
_validate_lock = asyncio.Lock()

# A confirmed probe 429 is remembered briefly so an immediately following
# refresh of the SAME provider reuses its Retry-After state instead of issuing
# a second /models request. Consumed once by the refresh flow.
_PROBE_RATE_LIMIT_TTL_SECONDS = 300.0
_probe_rate_limits: dict[str, dict[str, Any]] = {}

#: HTTP statuses that genuinely mean "this key is rejected". Every other
#: probe outcome (redirect, rate limit, server error, timeout, connection
#: error) is an availability/transport failure — never an invalid key — and
#: must not remove a configured provider from the provider/model list.
_AUTH_REJECT_STATUSES = frozenset({401, 403})

#: Grep this tag in the runtime logs to see exactly what a probe returned and
#: how discovery classified it (status code vs transport failure).
_PROBE_TRACE_TAG = "PROVIDER_DISCOVERY_PROBE"

#: Sanitized classification labels recorded in the probe trace.
_CLASSIFIED_AVAILABLE = "available"
_CLASSIFIED_AVAILABLE_UNVERIFIED = "available_unverified"
_CLASSIFIED_INVALID = "invalid"

#: URL query string embedded in an untrusted message (Gemini carries its key
#: as a query parameter, so a transport error may echo it).
_QUERY_RE = re.compile(r"\?[^\s'\")]+")
_MAX_TRACE_TEXT = 200


@dataclass(frozen=True)
class ProviderStatus:
    """The discovery status of a single provider."""
    name: str
    display_name: str
    env_var: str
    status: str  # "available", "detected", "invalid", "not_configured"
    has_key: bool
    validated: bool
    default_model: str
    base_url: str
    icon: str
    capability_kind: str = "chat"
    capabilities: list[str] = field(default_factory=list)


# ── Provider registry (the ONLY place provider metadata is defined) ──

_PROVIDERS: list[dict[str, Any]] = [
    {
        "name": "openrouter",
        "display_name": "OpenRouter",
        "env_vars": ["AI_OPENROUTER_API_KEY", "OPENROUTER_API_KEY"],
        "model_env": ["AI_OPENROUTER_MODEL", "OPENROUTER_MODEL"],
        "base_url_env": ["AI_OPENROUTER_BASE_URL", "OPENROUTER_BASE_URL"],
        "default_base_url": "https://openrouter.ai/api/v1",
        "default_model": "openrouter/auto",
        "icon": sym.ICON_P_OPENROUTER,
    },
    {
        "name": "groq",
        "display_name": "Groq",
        "env_vars": ["AI_GROQ_API_KEY", "GROQ_API_KEY"],
        "model_env": ["AI_GROQ_MODEL", "GROQ_MODEL"],
        "base_url_env": [],
        "default_base_url": "https://api.groq.com/openai/v1",
        "default_model": "llama-3.3-70b-versatile",
        "icon": sym.ICON_P_GROQ,
    },
    {
        "name": "gemini",
        "display_name": "Google Gemini",
        "env_vars": ["AI_GEMINI_API_KEY", "GEMINI_API_KEY"],
        "model_env": ["AI_GEMINI_MODEL", "GEMINI_MODEL"],
        "base_url_env": [],
        "default_base_url": "https://generativelanguage.googleapis.com/v1beta",
        # ONE source of truth for the default: the same id the runtime
        # provider is configured with (providers/base/defaults.py). Keeping a
        # retired id here made discovery advertise a model the API no longer
        # serves and injected it into every model test as a phantom target.
        "default_model": "gemini-2.5-flash",
        "icon": sym.ICON_P_GEMINI,
    },
    {
        "name": "openai",
        "display_name": "OpenAI",
        "env_vars": ["AI_OPENAI_API_KEY", "OPENAI_API_KEY"],
        "model_env": ["AI_OPENAI_MODEL", "OPENAI_MODEL"],
        "base_url_env": ["AI_OPENAI_BASE_URL", "OPENAI_BASE_URL"],
        "default_base_url": "https://api.openai.com/v1",
        "default_model": "gpt-4o",
        "icon": sym.ICON_P_OPENAI,
    },
    {
        "name": "mistral",
        "display_name": "Mistral AI",
        "env_vars": ["AI_MISTRAL_API_KEY", "MISTRAL_API_KEY"],
        "model_env": ["AI_MISTRAL_MODEL", "MISTRAL_MODEL"],
        "base_url_env": [],
        "default_base_url": "https://api.mistral.ai/v1",
        "default_model": "mistral-large-latest",
        "icon": sym.ICON_P_MISTRAL,
    },
    {
        "name": "cerebras",
        "display_name": "Cerebras",
        "env_vars": ["AI_CEREBRAS_API_KEY", "CEREBRAS_API_KEY"],
        "model_env": ["AI_CEREBRAS_MODEL", "CEREBRAS_MODEL"],
        "base_url_env": [],
        "default_base_url": "https://api.cerebras.ai/v1",
        "default_model": "llama-3.3-70b",
        "icon": sym.ICON_P_CEREBRAS,
    },
    {
        "name": "zai",
        "display_name": "Z.ai / GLM",
        "env_vars": ["AI_ZAI_API_KEY", "ZAI_API_KEY"],
        "model_env": ["AI_ZAI_MODEL", "ZAI_MODEL"],
        "base_url_env": ["AI_ZAI_BASE_URL", "ZAI_BASE_URL"],
        "default_base_url": "https://api.z.ai/api/paas/v4",
        "default_model": "glm-4.5-flash",
        "icon": sym.ICON_P_ZAI,
    },
    {
        "name": "sambanova",
        "display_name": "SambaNova Cloud",
        "env_vars": ["AI_SAMBANOVA_API_KEY", "SAMBANOVA_API_KEY"],
        "model_env": ["AI_SAMBANOVA_MODEL", "SAMBANOVA_MODEL"],
        "base_url_env": ["AI_SAMBANOVA_BASE_URL", "SAMBANOVA_BASE_URL"],
        "default_base_url": "https://api.sambanova.ai/v1",
        "default_model": "DeepSeek-V3-0324",
        "icon": sym.ICON_P_SAMBANOVA,
    },
    {
        "name": "nvidia",
        "display_name": "NVIDIA NIM",
        "env_vars": ["AI_NVIDIA_API_KEY", "NVIDIA_API_KEY"],
        "model_env": ["AI_NVIDIA_MODEL", "NVIDIA_MODEL"],
        "base_url_env": ["AI_NVIDIA_BASE_URL", "NVIDIA_BASE_URL"],
        "default_base_url": "https://integrate.api.nvidia.com/v1",
        "default_model": "qwen/qwen2.5-72b-instruct",
        "icon": sym.ICON_P_NVIDIA,
    },
    {
        "name": "cohere",
        "display_name": "Cohere",
        "env_vars": ["AI_COHERE_API_KEY", "COHERE_API_KEY"],
        "model_env": ["AI_COHERE_MODEL", "COHERE_MODEL"],
        "base_url_env": ["AI_COHERE_BASE_URL", "COHERE_BASE_URL"],
        "default_base_url": "https://api.cohere.com/compatibility/v1",
        "default_model": "command-r-plus",
        "icon": sym.ICON_P_COHERE,
    },
    {
        "name": "siliconflow",
        "display_name": "SiliconFlow",
        "env_vars": ["AI_SILICONFLOW_API_KEY", "SILICONFLOW_API_KEY"],
        "model_env": ["AI_SILICONFLOW_MODEL", "SILICONFLOW_MODEL"],
        "base_url_env": ["AI_SILICONFLOW_BASE_URL", "SILICONFLOW_BASE_URL"],
        "default_base_url": "https://api.siliconflow.cn/v1",
        "default_model": "Qwen/Qwen2.5-72B-Instruct",
        "icon": sym.ICON_P_SILICONFLOW,
    },
    {
        "name": "fireworks",
        "display_name": "Fireworks AI",
        "env_vars": ["AI_FIREWORKS_API_KEY", "FIREWORKS_API_KEY"],
        "model_env": ["AI_FIREWORKS_MODEL", "FIREWORKS_MODEL"],
        "base_url_env": ["AI_FIREWORKS_BASE_URL", "FIREWORKS_BASE_URL"],
        "default_base_url": "https://api.fireworks.ai/inference/v1",
        "default_model": "accounts/fireworks/models/llama-v3p3-70b-instruct",
        "icon": sym.ICON_P_FIREWORKS,
    },
    {
        "name": "nararouter",
        "display_name": "NaraRouter",
        "env_vars": ["AI_NARAROUTER_API_KEY", "NARAROUTER_API_KEY"],
        "model_env": ["AI_NARAROUTER_MODEL", "NARAROUTER_MODEL"],
        "base_url_env": ["AI_NARAROUTER_BASE_URL", "NARAROUTER_BASE_URL"],
        "default_base_url": "https://router.bynara.id/v1",
        "default_model": "deepseek-v4-flash",
        "icon": sym.ICON_P_NARAROUTER,
    },
    {
        "name": "cloudflare",
        "display_name": "Cloudflare Workers AI",
        "env_vars": ["AI_CLOUDFLARE_API_TOKEN", "CLOUDFLARE_API_TOKEN"],
        "model_env": ["AI_CLOUDFLARE_MODEL", "CLOUDFLARE_MODEL"],
        "base_url_env": ["AI_CLOUDFLARE_BASE_URL", "CLOUDFLARE_BASE_URL"],
        # Workers AI is account-scoped: the endpoint embeds the account id, so
        # both the token and the account id are required configuration.
        "account_id_env": ["AI_CLOUDFLARE_ACCOUNT_ID", "CLOUDFLARE_ACCOUNT_ID"],
        "default_base_url": (
            "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/v1"
        ),
        "default_model": "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
        "icon": sym.ICON_P_CLOUDFLARE,
    },
    {
        "name": "exa",
        "display_name": "Exa Search",
        "env_vars": ["EXA_API_KEY"],
        "model_env": [],
        "base_url_env": [],
        "default_base_url": "https://api.exa.ai",
        "default_model": "",
        "icon": sym.ICON_P_EXA,
        "capability_kind": "web_search",
        "capabilities": ["web_search"],
    },
]


def _sanitize_url(url: str) -> str:
    """Return a log-safe probe URL: scheme, host, port, and path only.

    Credentials and the query string are dropped.
    """
    try:
        parts = urlsplit(url)
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return "<unparseable-url>"
    if not parts.scheme or not parts.hostname:
        return "<unparseable-url>"
    return f"{parts.scheme}://{parts.hostname}{port}{parts.path}"


def _sanitize_text(text: str, secret: str = "") -> str:
    """Redact a credential and any URL query string, collapse, and truncate."""
    out = str(text)
    if secret:
        out = out.replace(secret, "***")
    out = _QUERY_RE.sub("?<redacted>", out)
    return " ".join(out.split())[:_MAX_TRACE_TEXT]


def _cause_chain(exc: BaseException) -> str:
    """Return the class-name chain of an exception's cause/context.

    Only type names are traced — never the nested messages, which are
    untrusted and may echo transport internals.
    """
    names: list[str] = []
    seen: set[int] = set()
    cause = exc.__cause__ or exc.__context__
    while cause is not None and id(cause) not in seen and len(names) < 4:
        seen.add(id(cause))
        names.append(type(cause).__name__)
        cause = cause.__cause__ or cause.__context__
    return ">".join(names) if names else "none"


def _trace_probe(
    provider: str,
    probe_url: str,
    http_status: int | None,
    classification: str,
    validated: bool,
    detail: str,
) -> None:
    """Emit the sanitized probe/classification diagnostic trace."""
    logger.info(
        "%s provider=%s probe_url=%s http_status=%s classification=%s validated=%s detail=%s",
        _PROBE_TRACE_TAG,
        provider,
        _sanitize_url(probe_url),
        http_status if http_status is not None else "none",
        classification,
        validated,
        detail,
    )


def _get_env(keys: list[str]) -> str:
    for key in keys:
        val = os.getenv(key, "").strip()
        if val:
            return val
    return ""


def _scan_provider(p: dict[str, Any]) -> ProviderStatus:
    """Scan ENV for a single provider and return its status."""
    api_key = _get_env(p["env_vars"])
    model = _get_env(p["model_env"]) or p["default_model"]
    base_url = _get_env(p["base_url_env"]) or p["default_base_url"]
    capability_kind = p.get("capability_kind", "chat")
    capabilities = list(p.get("capabilities", []))

    # Account-scoped providers have no addressable endpoint without their
    # account id, so an incomplete configuration is reported as not_configured
    # instead of advertising a URL that cannot resolve.
    account_id_env = p.get("account_id_env") or []
    account_id = _get_env(account_id_env) if account_id_env else ""
    if account_id_env:
        base_url = base_url.format(account_id=account_id) if account_id else ""

    if not api_key or (account_id_env and not base_url):
        return ProviderStatus(
            name=p["name"],
            display_name=p["display_name"],
            env_var=p["env_vars"][0],
            status="not_configured",
            has_key=False,
            validated=False,
            default_model=model,
            base_url=base_url,
            icon=p["icon"],
            capability_kind=capability_kind,
            capabilities=capabilities,
        )

    return ProviderStatus(
        name=p["name"],
        display_name=p["display_name"],
        env_var=p["env_vars"][0],
        status="available" if capability_kind != "chat" else "detected",
        has_key=True,
        validated=False,
        default_model=model,
        base_url=base_url,
        icon=p["icon"],
        capability_kind=capability_kind,
        capabilities=capabilities,
    )


async def _validate_provider(
    status: ProviderStatus, *, record_rate_limit: bool = False
) -> ProviderStatus:
    """Make a lightweight API call to validate the API key."""
    if not status.has_key:
        return status

    api_key = _get_env(
        next(p["env_vars"] for p in _PROVIDERS if p["name"] == status.name)
    )

    # Retrieval capabilities do not expose an LLM /models endpoint. Their
    # key is enough for discovery to expose the configured capability; the
    # runtime ProviderManager performs the real search health check.
    if status.capability_kind != "chat":
        return _make_available(status)

    params: dict[str, Any] | None = None
    if status.name == "gemini":
        # Gemini documents the key in ``x-goog-api-key``, so the probe URL never
        # carries the credential (and the sanitized trace records a key-free
        # URL by construction, not only because the query was stripped).
        url = f"{status.base_url}/models"
        headers: dict[str, str] = {"x-goog-api-key": api_key}
        params = {"pageSize": 1}
    else:
        url = f"{status.base_url}/models"
        headers = {"Authorization": f"Bearer {api_key}"}

    try:
        async with httpx.AsyncClient(
            timeout=10,
            **egress.async_client_kwargs("ai_discovery", status.name),
        ) as client:
            resp = await client.get(url, headers=headers, params=params)
        if record_rate_limit:
            if resp.status_code == 429:
                from backend.ai.model_discovery import _parse_retry_after
                raw_headers = getattr(resp, "headers", None)
                retry_header = raw_headers.get("retry-after") if hasattr(raw_headers, "get") else None
                _probe_rate_limits[status.name] = {
                    "http_status": 429,
                    "retry_after": _parse_retry_after(retry_header),
                    "recorded_at": time.monotonic(),
                }
            else:
                _probe_rate_limits.pop(status.name, None)
        return _classify_probe(status, resp.status_code, url)
    except Exception as exc:
        if record_rate_limit:
            _probe_rate_limits.pop(status.name, None)
        # A transport failure (timeout, connection error, ...) says nothing
        # about the key: the provider stays configured and selectable.
        _trace_probe(
            status.name,
            url,
            None,
            _CLASSIFIED_AVAILABLE_UNVERIFIED,
            False,
            "transport_error "
            f"exc_type={type(exc).__name__} cause={_cause_chain(exc)} "
            f"message='{_sanitize_text(exc, api_key)}'",
        )
        logger.warning(
            "Provider discovery: '%s' probe inconclusive (%s) — keeping it configured",
            status.name, _sanitize_text(exc, api_key),
        )
        return _make_available(status, verified=False)


def _classify_probe(
    status: ProviderStatus, http_status: int, url: str = ""
) -> ProviderStatus:
    """Map a probe HTTP status to a provider status (never a false rejection)."""
    if http_status == 200:
        _trace_probe(
            status.name, url, http_status, _CLASSIFIED_AVAILABLE, True, "probe_ok"
        )
        return _make_available(status)
    if http_status in _AUTH_REJECT_STATUSES:
        _trace_probe(
            status.name, url, http_status, _CLASSIFIED_INVALID, False, "auth_rejected"
        )
        return _make_invalid(status, f"HTTP {http_status}")
    _trace_probe(
        status.name,
        url,
        http_status,
        _CLASSIFIED_AVAILABLE_UNVERIFIED,
        False,
        "non_auth_http_status",
    )
    logger.warning(
        "Provider discovery: '%s' probe inconclusive (HTTP %d) — keeping it configured",
        status.name, http_status,
    )
    return _make_available(status, verified=False)


def _make_available(status: ProviderStatus, verified: bool = True) -> ProviderStatus:
    return ProviderStatus(
        name=status.name,
        display_name=status.display_name,
        env_var=status.env_var,
        status="available",
        has_key=True,
        validated=verified,
        default_model=status.default_model,
        base_url=status.base_url,
        icon=status.icon,
        capability_kind=status.capability_kind,
        capabilities=list(status.capabilities),
    )


def _make_invalid(status: ProviderStatus, reason: str) -> ProviderStatus:
    return ProviderStatus(
        name=status.name,
        display_name=status.display_name,
        env_var=status.env_var,
        status="invalid",
        has_key=True,
        validated=False,
        default_model=status.default_model,
        base_url=status.base_url,
        icon=status.icon,
        capability_kind=status.capability_kind,
        capabilities=list(status.capabilities),
    )


async def discover_providers(force_refresh: bool = False) -> list[ProviderStatus]:
    """Discover all providers, validate keys, and return their statuses.

    Results are cached for 5 minutes unless force_refresh is True.
    """
    now = time.time()
    if not force_refresh and _cache["results"] and (now - _cache["timestamp"]) < _CACHE_TTL:
        return _cache["results"]

    async with _validate_lock:
        scanned = [_scan_provider(p) for p in _PROVIDERS]
        to_validate = [s for s in scanned if s.has_key]
        validated = await asyncio.gather(
            *[_validate_provider(s) for s in to_validate],
            return_exceptions=True,
        )
        val_map: dict[str, ProviderStatus] = {}
        for v in validated:
            if isinstance(v, ProviderStatus):
                val_map[v.name] = v

        results: list[ProviderStatus] = []
        for s in scanned:
            if s.name in val_map:
                results.append(val_map[s.name])
            else:
                results.append(s)

        _cache["timestamp"] = now
        _cache["results"] = results
        return results


def get_available_providers(results: list[ProviderStatus] | None = None) -> list[ProviderStatus]:
    """Return only providers with status 'available'."""
    if results is None:
        results = _cache.get("results", [])
    return [r for r in results if r.status == "available"]


def get_detected_providers(results: list[ProviderStatus] | None = None) -> list[ProviderStatus]:
    """Return providers that have a key (available + detected + invalid)."""
    if results is None:
        results = _cache.get("results", [])
    return [r for r in results if r.has_key]


def get_not_configured_providers(results: list[ProviderStatus] | None = None) -> list[ProviderStatus]:
    """Return providers with no API key configured."""
    if results is None:
        results = _cache.get("results", [])
    return [r for r in results if not r.has_key]


def scan_provider_configs() -> list[ProviderStatus]:
    """ENV-only provider scan (no network probe, no cache write)."""
    return [_scan_provider(p) for p in _PROVIDERS]


async def probe_provider(name: str) -> ProviderStatus | None:
    """Validate ONE provider's configured key (no global cache write)."""
    info = get_provider_info(name)
    if info is None:
        return None
    _probe_rate_limits.pop(name, None)
    status = _scan_provider(info)
    if not status.has_key:
        return status
    return await _validate_provider(status, record_rate_limit=True)


def consume_probe_rate_limit(name: str) -> dict[str, Any] | None:
    """Take the recent probe 429 result for one provider, if any."""
    entry = _probe_rate_limits.pop(name, None)
    if not isinstance(entry, dict):
        return None
    recorded_at = float(entry.get("recorded_at") or 0.0)
    if time.monotonic() - recorded_at > _PROBE_RATE_LIMIT_TTL_SECONDS:
        return None
    return {
        "http_status": entry.get("http_status", 429),
        "retry_after": entry.get("retry_after"),
    }


def clear_probe_rate_limit(name: str) -> None:
    """Drop any remembered probe 429 for one provider."""
    _probe_rate_limits.pop(name, None)


def get_provider_info(name: str) -> dict[str, Any] | None:
    """Return the raw provider metadata dict for a provider name."""
    for p in _PROVIDERS:
        if p["name"] == name:
            return p
    return None


def get_supported_provider_names() -> list[str]:
    """Return all supported provider names."""
    return [p["name"] for p in _PROVIDERS]


def get_wizard_info() -> list[dict[str, str]]:
    """Return provider info for the configuration wizard.

    Each entry has: name, display_name, env_var, instructions.
    """
    return [
        {
            "name": p["name"],
            "display_name": p["display_name"],
            "env_var": p["env_vars"][0],
            "extra_env": list(p.get("account_id_env", [])[:1]),
            "icon": p["icon"],
            "capability_kind": p.get("capability_kind", "chat"),
            "capabilities": list(p.get("capabilities", [])),
        }
        for p in _PROVIDERS
    ]
