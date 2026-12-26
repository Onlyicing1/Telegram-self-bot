"""
Model Discovery — queries provider APIs for available models.

When the user selects a provider, this module queries the provider's
API to download the list of available models. Models are cached in
memory with a TTL (configurable via ``MODEL_DISCOVERY_CACHE_TTL``,
default 600s). The user can manually refresh.

Behavior:
  - Chat-capable filtering: models that are obviously not usable for
    normal text chat (embeddings, whisper, tts, moderation, dall-e,
    image/audio generation, rerank, realtime, guard, search) are
    excluded from discovery results.
  - Fallback catalog: if a provider's model-list API fails or returns
    nothing, a centralized per-provider fallback catalog
    (``_FALLBACK_CATALOG`` — the ONE place to update offline model
    lists) is used so the UI still has models to show.
  - Pagination: a provider whose ``/models`` contract paginates is
    followed to its last page (currently Gemini's ``nextPageToken``).
    A chain that does not finish is reported ``incomplete`` and its
    partial page set is discarded, never published as the catalog.
    Providers that return the complete catalog in one response
    (OpenRouter, OpenAI, Groq, Mistral, Cerebras, ...) need no paging —
    for those the single response IS the complete list, so a "missing
    free model" there is an ordering/filtering problem, never a page.
    Gemini's page token is opaque and may contain URL-reserved
    characters, so query parameters are always handed to httpx
    (never concatenated) and the key travels in the documented
    ``x-goog-api-key`` header — a key never appears in a URL.
  - Per-provider fetch locks: a slow provider never blocks another.
  - The cache is tied to the credential + base URL it was fetched with,
    so configuring a new key (or endpoint) refreshes the catalog instead
    of serving the previous key's result until the TTL expires.

Usage:
    from backend.ai.model_discovery import fetch_models, get_cached_models
    models = await fetch_models("openrouter", api_key, base_url)
    cached = get_cached_models("openrouter")
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from backend.observability import egress_attribution as egress

logger = logging.getLogger(__name__)

_CACHE_TTL = int(os.getenv("MODEL_DISCOVERY_CACHE_TTL", "600"))  # seconds
# Hard bound on followed pagination links so a misbehaving provider can never
# turn discovery into an unbounded request loop. The Gemini /models contract
# is the only registered one that paginates (``nextPageToken``).
_MAX_DISCOVERY_PAGES = 10
_model_cache: dict[str, dict[str, Any]] = {}  # provider_name -> {"models": [...], "timestamp": float}
_locks: dict[str, asyncio.Lock] = {}
_last_source: dict[str, str] = {}  # provider_name -> "api" | "fallback"
_last_http_status: dict[str, int] = {}  # provider_name -> last non-200 /models status
_last_retry_after: dict[str, float] = {}  # provider_name -> provider Retry-After seconds

# Structured outcome of the most recent discovery. ``source`` alone cannot
# distinguish a live catalog from a curated one (both can be non-empty), an
# API that returned nothing usable from an API that failed, or a COMPLETE
# paginated catalog from a partial one. The status is what makes those
# states distinguishable without inventing a second catalog.
_DISCOVERY_OK = "ok"
_DISCOVERY_EMPTY = "empty"
_DISCOVERY_ERROR = "error"
_DISCOVERY_INCOMPLETE = "incomplete"
_last_status: dict[str, str] = {}  # provider_name -> one of the constants above

# Substrings that identify models NOT usable for normal text chat.
#
# This is a diagnostic-correctness list, not decoration: the chat diagnostic
# sends ONE standard text completion, so a model that only transcribes,
# speaks, generates images/video, embeds, reranks or guards must never be
# offered as a chat target — it would be reported as a broken chat model for
# refusing an operation it never claimed to support.
_EXCLUDE_SUBSTRINGS = (
    "embedding",
    "whisper",
    "transcribe",
    "tts-",
    "tts_",
    "-tts",
    "speech",
    "moderation",
    "dall-e",
    "dall_e",
    "image",
    "audio",
    "rerank",
    "realtime",
    "guard",
    "search",
    "stt",
    "sora",
    "veo",
)


def is_chat_capable(model_id: str) -> bool:
    """True when a model id looks usable for normal text chat.

    Conservative blocklist — chat-capable multimodal models (e.g. gpt-4o,
    gemini-2.5-flash) are kept; clearly non-chat model families
    (embeddings, whisper, tts, moderation, dall-e, image/audio gen,
    rerank, realtime, guardrails, search) are excluded.
    """
    if not model_id:
        return False
    low = model_id.lower()
    return not any(s in low for s in _EXCLUDE_SUBSTRINGS)


# ── Centralized fallback catalog (offline model lists) ──
# Used ONLY when a provider's model-list API is unreachable or empty.
# This is the single place to update curated model names.
_FALLBACK_CATALOG: dict[str, list[str]] = {
    "gemini": [
        "gemini-2.5-flash",
        "gemini-2.5-pro",
    ],
    "openai": [
        "gpt-4o",
        "gpt-4o-mini",
        "gpt-4.1",
        "gpt-4.1-mini",
        "gpt-3.5-turbo",
    ],
    "openrouter": [
        "openrouter/auto",
        "openai/gpt-4o",
        "anthropic/claude-3.5-sonnet",
        "google/gemini-2.0-flash-001",
    ],
    "groq": [
        "llama-3.3-70b-versatile",
        "llama-3.1-8b-instant",
        "mixtral-8x7b-32768",
    ],
    "cerebras": [
        "llama-3.3-70b",
        "llama-3.1-8b",
    ],
    "mistral": [
        "mistral-large-latest",
        "mistral-small-latest",
        "open-mistral-nemo",
    ],
    "zai": [
        "glm-4.5-flash",
        "glm-4-flash",
        "glm-4-plus",
    ],
    "sambanova": [
        "DeepSeek-V3-0324",
        "DeepSeek-R1",
        "Meta-Llama-3.3-70B-Instruct",
    ],
    "nvidia": [
        "qwen/qwen2.5-72b-instruct",
        "deepseek-ai/deepseek-r1",
    ],
    "cohere": [
        "command-r-plus",
        "command-r7b-12-2024",
        "command-a-03-2025",
    ],
    "siliconflow": [
        "Qwen/Qwen2.5-72B-Instruct",
        "Qwen/Qwen2.5-32B-Instruct",
        "deepseek-ai/DeepSeek-V3",
    ],
    "fireworks": [
        "accounts/fireworks/models/llama-v3p3-70b-instruct",
        "accounts/fireworks/models/qwen2p5-72b-instruct",
    ],
    "nararouter": [
        "deepseek-v4-flash",
        "deepseek-v4-pro",
        "kimi-k2.5",
        "gemini-3.1-pro",
    ],
    # Workers AI answers no OpenAI-style /models request, so its catalog is
    # always this list. Ids are the full ``@cf/...`` model names (documented
    # function-calling capable); a paid-plan-only model is never listed.
    "cloudflare": [
        "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
        "@cf/meta/llama-4-scout-17b-16e-instruct",
        "@cf/openai/gpt-oss-120b",
        "@cf/qwen/qwen3-30b-a3b-fp8",
    ],
}


def fallback_catalog() -> dict[str, list[str]]:
    """Copy of the curated offline model catalog, keyed by provider.

    Used only when the provider's model-list API is unreachable/empty, and by
    ``ProviderManager`` as the last-resort candidate source for a provider whose
    configured model the router already proved unavailable. It is curated
    repository data, never a live-availability claim, and every candidate is
    still re-proven by a real attempt.
    """
    return {name: list(models) for name, models in _FALLBACK_CATALOG.items()}


def _get_lock(provider_name: str) -> asyncio.Lock:
    return _locks.setdefault(provider_name, asyncio.Lock())


@dataclass(frozen=True)
class ModelInfo:
    """A single model from a provider's API."""
    id: str
    name: str
    provider: str = ""
    context_length: int = 0
    description: str = ""
    is_alias: bool = False
    capabilities: list[str] = field(default_factory=list)
    # Metadata-driven ONLY: True when the provider's pricing reports $0 for
    # both prompt and completion (OpenRouter-style ``pricing`` block). A name
    # containing "free" alone never sets this — only authoritative pricing.
    is_free: bool = False


def _is_free_pricing(raw_model: dict[str, Any]) -> bool:
    """True when provider metadata prices BOTH prompt and completion at $0.

    Authoritative-metadata detection only (OpenRouter ``pricing`` block).
    Anything absent, malformed, or non-zero means NOT free — a model is
    never labeled free because of its name.
    """
    pricing = raw_model.get("pricing")
    if not isinstance(pricing, dict):
        return False

    def _zero(key: str) -> bool:
        try:
            return float(pricing.get(key)) == 0.0
        except (TypeError, ValueError):
            return False

    return _zero("prompt") and _zero("completion")


def order_models_for_selector(models: list[ModelInfo]) -> list[ModelInfo]:
    """Deterministic selector ordering: genuinely-free models pinned first.

    Both groups stay alphabetically sorted by display name; the original
    list is never mutated and models are never duplicated or dropped.
    When metadata is unavailable no model carries ``is_free`` and this is
    a plain alphabetical sort — it degrades gracefully.
    """
    free = sorted((m for m in models if m.is_free), key=lambda m: m.name.lower())
    rest = sorted((m for m in models if not m.is_free), key=lambda m: m.name.lower())
    return free + rest


def get_model_context_length(provider_name: str, model_id: str) -> int:
    """Authoritative context limit from cached discovery metadata (no I/O).

    Returns 0 when unknown — callers must treat 0 as "limit unavailable"
    and never invent one. Reads only the in-memory discovery cache; the
    async UI panels refresh the cache via ``fetch_models`` before calling.
    """
    for m in get_cached_models(provider_name):
        if m.id == model_id and m.context_length > 0:
            return m.context_length
    return 0


def _build_fallback_models(provider_name: str) -> list[ModelInfo]:
    """Build ModelInfo list from the centralized fallback catalog."""
    ids = _FALLBACK_CATALOG.get(provider_name, [])
    return [
        ModelInfo(
            id=mid,
            name=mid.split("/")[-1] if "/" in mid else mid,
            provider=provider_name,
        )
        for mid in ids
    ]


def fallback_models(provider_name: str) -> list[ModelInfo]:
    """The provider's curated catalog — the ONE offline model list.

    Public accessor for the single ``_FALLBACK_CATALOG`` above. A diagnostic
    that cannot (or must not) query a provider reads the same catalog the
    live discovery path falls back to, so there is never a second list.
    """
    return _build_fallback_models(provider_name)


def get_last_fetch_source(provider_name: str) -> str:
    """Return 'api' or 'fallback' for the most recent fetch of a provider."""
    return _last_source.get(provider_name, "")


def _parse_retry_after(value: Any) -> float | None:
    """Provider Retry-After header in seconds (delta or HTTP date)."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = (when.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, float(seconds))


def get_last_fetch_error(provider_name: str) -> dict[str, Any]:
    """HTTP status + Retry-After of the last failed discovery, when known."""
    return {
        "http_status": _last_http_status.get(provider_name),
        "retry_after": _last_retry_after.get(provider_name),
    }


def get_last_fetch_status(provider_name: str) -> str:
    """Return the structured outcome of the most recent fetch.

    ``ok``       — the provider answered with a COMPLETE catalog.
    ``empty``    — the provider answered, but no chat-capable model exists.
    ``error``    — the request failed (network, auth, HTTP, parse).
    ``incomplete`` — pagination did not finish, so the partial page set was
                     discarded instead of being published as a catalog.

    Empty string means no fetch has run in this process.
    """
    return _last_status.get(provider_name, "")


def reset_fetch_source(provider_name: str) -> None:
    """Forget a provider's recorded provenance before a fresh fetch.

    A caller that needs THIS fetch's provenance must not inherit an earlier
    one — including from an injected fetch that records nothing, where the
    answer is "unknown" rather than a stale claim.
    """
    _last_source.pop(provider_name, None)
    _last_status.pop(provider_name, None)
    _last_http_status.pop(provider_name, None)
    _last_retry_after.pop(provider_name, None)


def _config_fingerprint(api_key: str, base_url: str) -> str:
    """Cache key material for ONE credential + endpoint pair.

    A digest, never the key: the cache holds no secret, and a changed key or
    base URL can never be served a previous configuration's catalog.
    """
    material = f"{api_key}\u0000{base_url}".encode("utf-8")
    return hashlib.sha256(material).hexdigest()


async def fetch_models(
    provider_name: str,
    api_key: str,
    base_url: str,
    force_refresh: bool = False,
) -> list[ModelInfo]:
    """Query a provider's API for available models.

    Returns a list of chat-capable ModelInfo objects. Caches results
    for the configured TTL. Falls back to the centralized catalog when
    the API is unreachable, returns no chat-capable models, or does not
    finish paginating; ``get_last_fetch_status`` reports which case it
    was.
    """
    fingerprint = _config_fingerprint(api_key, base_url)

    def _cache_hit() -> bool:
        cached = _model_cache.get(provider_name)
        return bool(
            not force_refresh
            and cached
            and cached.get("fingerprint") == fingerprint
            and (time.time() - cached["timestamp"]) < _CACHE_TTL
        )

    if _cache_hit():
        return _remember_cached(provider_name)

    async with _get_lock(provider_name):
        if _cache_hit():
            return _remember_cached(provider_name)

        _last_http_status.pop(provider_name, None)
        _last_retry_after.pop(provider_name, None)
        if provider_name == "gemini":
            models, status = await _fetch_gemini_models(api_key, base_url)
        else:
            models, status = await _fetch_openai_compat_models(provider_name, api_key, base_url)

        # Only a COMPLETE, non-empty API catalog is published as the live one.
        # A partial page set or a failed request is never cached or published
        # as "the catalog": the curated offline list is the honest degraded
        # answer, and the structured status records WHICH state produced it.
        if models and status == _DISCOVERY_OK:
            _last_source[provider_name] = "api"
            _last_status[provider_name] = _DISCOVERY_OK
            _model_cache[provider_name] = {
                "models": models,
                "timestamp": time.time(),
                "fingerprint": fingerprint,
                "status": _DISCOVERY_OK,
            }
            return models

        if status == _DISCOVERY_OK:
            status = _DISCOVERY_EMPTY
        fallback = _build_fallback_models(provider_name)
        _last_status[provider_name] = status
        if fallback:
            logger.info(
                "Model discovery: %s %s — using fallback catalog (%d models)",
                provider_name, status, len(fallback),
            )
            _last_source[provider_name] = "fallback"
        else:
            _last_source.pop(provider_name, None)
        _model_cache[provider_name] = {
            "models": fallback,
            "timestamp": time.time(),
            "fingerprint": fingerprint,
            "status": status,
        }
        return fallback


def _remember_cached(provider_name: str) -> list[ModelInfo]:
    """Serve one cache entry and re-state its provenance consistently."""
    cached = _model_cache[provider_name]
    status = str(cached.get("status") or _DISCOVERY_OK)
    _last_status[provider_name] = status
    _last_source[provider_name] = "api" if status == _DISCOVERY_OK else "fallback"
    return cached["models"]


async def _fetch_openai_compat_models(
    provider_name: str,
    api_key: str,
    base_url: str,
) -> tuple[list[ModelInfo], str]:
    """Fetch models from an OpenAI-compatible /models endpoint.

    Returns ``(models, status)``. The OpenAI-compatible contract returns the
    complete catalog in one response, so a non-200 or a transport/parse
    failure is an ``error`` — never an empty catalog.
    """
    url = f"{base_url}/models"
    headers = {"Authorization": f"Bearer {api_key}"}

    try:
        async with httpx.AsyncClient(
            timeout=15,
            **egress.async_client_kwargs("ai_discovery", provider_name),
        ) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                _last_http_status[provider_name] = resp.status_code
                retry_after = _parse_retry_after(resp.headers.get("retry-after"))
                if retry_after is not None:
                    _last_retry_after[provider_name] = retry_after
                logger.warning("Model discovery: %s returned %d", provider_name, resp.status_code)
                return [], _DISCOVERY_ERROR

            data = resp.json()
            raw_models = data.get("data", [])

            models: list[ModelInfo] = []
            for m in raw_models:
                model_id = m.get("id", "")
                if not model_id:
                    continue
                if not is_chat_capable(model_id):
                    continue

                context_length = 0
                ctx = m.get("context_length") or m.get("max_context_length") or 0
                if isinstance(ctx, (int, float)):
                    context_length = int(ctx)

                display_name = model_id.split("/")[-1] if "/" in model_id else model_id

                caps: list[str] = []
                raw_caps = m.get("capabilities") if isinstance(m.get("capabilities"), dict) else {}
                # Metadata-driven filter: when the provider explicitly says
                # the model is NOT text-capable (e.g. OpenRouter's
                # capabilities.text: false), exclude it even if the name
                # gives no hint (image/video/audio-only models).
                if "text" in raw_caps and raw_caps.get("text") is False:
                    continue
                for cap_name, enabled in raw_caps.items():
                    if enabled is True:
                        caps.append(str(cap_name))

                models.append(ModelInfo(
                    id=model_id,
                    name=display_name,
                    provider=provider_name,
                    context_length=context_length,
                    description=m.get("description", ""),
                    is_alias=bool(m.get("is_alias", False)),
                    capabilities=caps,
                    is_free=_is_free_pricing(m),
                ))

            models.sort(key=lambda m: m.name.lower())
            return models, _DISCOVERY_OK

    except Exception as exc:
        logger.warning("Model discovery: %s fetch failed: %s", provider_name, exc)
        return [], _DISCOVERY_ERROR


async def _fetch_gemini_models(api_key: str, base_url: str) -> tuple[list[ModelInfo], str]:
    """Fetch models from the Gemini API, following ``nextPageToken``.

    The Gemini ``/models`` contract paginates: a response may carry a
    ``nextPageToken`` that must be sent back as ``pageToken`` to reach the
    remaining models. Reading only the first page silently hides every
    model beyond it, so the full chain is followed (bounded by
    ``_MAX_DISCOVERY_PAGES``).

    A chain that does not finish — a later page fails, or the bound is hit
    with a token still pending — is ``incomplete`` and its partial page set
    is DISCARDED. Publishing those models as the catalog silently hides
    every model on the missing pages; the caller falls back to the curated
    list and reports the incomplete status instead.

    The token is opaque (base64url, may contain ``+``/``/``/``=``), so it is
    passed as an httpx query PARAMETER — raw concatenation let a ``+`` decode
    as a space, the follow-up request 400ed, and every model on the later
    pages silently disappeared. Authentication uses Gemini's documented
    ``x-goog-api-key`` header, so no key-bearing URL is ever built.
    """
    models: list[ModelInfo] = []
    seen: set[str] = set()
    page_token = ""
    pages_read = 0
    complete = False
    url = f"{base_url}/models"
    headers = {"x-goog-api-key": api_key}

    try:
        async with httpx.AsyncClient(
            timeout=15,
            **egress.async_client_kwargs("ai_discovery", "gemini"),
        ) as client:
            while pages_read < _MAX_DISCOVERY_PAGES:
                params: dict[str, Any] = {"pageSize": 100}
                if page_token:
                    params["pageToken"] = page_token
                resp = await client.get(url, params=params, headers=headers)
                if resp.status_code != 200:
                    _last_http_status["gemini"] = resp.status_code
                    retry_after = _parse_retry_after(resp.headers.get("retry-after"))
                    if retry_after is not None:
                        _last_retry_after["gemini"] = retry_after
                    logger.warning(
                        "Model discovery: gemini returned %d on page %d of %d",
                        resp.status_code, pages_read + 1, _MAX_DISCOVERY_PAGES,
                    )
                    return [], (
                        _DISCOVERY_ERROR if pages_read == 0 else _DISCOVERY_INCOMPLETE
                    )

                data = resp.json()
                for m in data.get("models", []):
                    model_name = m.get("name", "").replace("models/", "")
                    if not model_name or model_name in seen:
                        continue
                    if not is_chat_capable(model_name):
                        continue

                    supports_generation = "generateContent" in m.get("supportedGenerationMethods", [])
                    if not supports_generation:
                        continue

                    seen.add(model_name)
                    context_length = 0
                    input_limit = m.get("inputTokenLimit", 0)
                    if isinstance(input_limit, (int, float)):
                        context_length = int(input_limit)

                    models.append(ModelInfo(
                        id=model_name,
                        name=model_name,
                        provider="gemini",
                        context_length=context_length,
                        description=m.get("description", ""),
                        capabilities=list(m.get("supportedGenerationMethods", [])),
                    ))

                pages_read += 1
                page_token = str(data.get("nextPageToken") or "")
                if not page_token:
                    complete = True
                    break

        if not complete:
            logger.warning(
                "Model discovery: gemini pagination still had a page token after "
                "%d pages — discarding the partial catalog",
                _MAX_DISCOVERY_PAGES,
            )
            return [], _DISCOVERY_INCOMPLETE

        models.sort(key=lambda m: m.name.lower())
        return models, _DISCOVERY_OK

    except Exception as exc:
        logger.warning("Model discovery: gemini fetch failed: %s", exc)
        return [], _DISCOVERY_ERROR


def get_cached_models(provider_name: str) -> list[ModelInfo]:
    """Return cached models for a provider, or empty list."""
    cached = _model_cache.get(provider_name)
    if cached:
        return cached["models"]
    return []


def clear_cache(provider_name: str | None = None) -> None:
    """Clear model cache for a provider, or all if None."""
    if provider_name is None:
        _model_cache.clear()
        _last_source.clear()
        _last_status.clear()
        _last_http_status.clear()
        _last_retry_after.clear()
    else:
        _model_cache.pop(provider_name, None)
        _last_source.pop(provider_name, None)
        _last_status.pop(provider_name, None)
        _last_http_status.pop(provider_name, None)
        _last_retry_after.pop(provider_name, None)


def get_api_key_for_provider(provider_name: str) -> str:
    """Get the API key for a provider from ENV."""
    from backend.ai.discovery import _get_env, _PROVIDERS
    for p in _PROVIDERS:
        if p["name"] == provider_name:
            return _get_env(p["env_vars"])
    return ""


def get_base_url_for_provider(provider_name: str) -> str:
    """Get the base URL for a provider from ENV or defaults."""
    from backend.ai.discovery import _get_env, _PROVIDERS
    for p in _PROVIDERS:
        if p["name"] == provider_name:
            base_url = _get_env(p["base_url_env"])
            return base_url or p["default_base_url"]
    return ""
