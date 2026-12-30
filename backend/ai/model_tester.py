"""
AI Model Availability Tester — lightweight diagnostic testing system.

Tests configured AI providers and models to determine real-time usability
without polluting conversation history or database state.

Flow:
  1. Enumerate EVERY chat provider in the registry — configured or not. The
     owner's selected provider/model is never consulted: this is an
     independent diagnostic, not a test of the current selection.
  2. For a provider with a key, discover its live model catalog (falling
     back to the centralized catalog when that is empty or unusable);
     without a key, read that same catalog and issue NO request. Every
     model that genuinely accepts the standard chat completion becomes a
     target — no budget, cap, slice or priority queue drops one.
  3. Test candidates concurrently (bounded semaphore) with per-model
     timeouts; a slow/failed provider never blocks the others.
  4. Classify every result deterministically and return a structured
     payload with a rich summary.
  5. Publish the AVAILABLE results as the runtime model-level fallback
     pool (free-first, configured model excluded). Discovery alone never
     qualifies a model, and neither the response/display cap nor an
     unattempted target can enter the pool. A COMPLETE feed is also persisted
     for the startup restore; a partial run publishes nothing.

Classification statuses:
  AVAILABLE, NOT_CONFIGURED, AUTH_ERROR, RATE_LIMITED,
  INSUFFICIENT_CREDITS, TIMEOUT, INVALID_MODEL, BLOCKED,
  PROVIDER_ERROR, UNKNOWN_ERROR, NOT_ATTEMPTED

``NOT_ATTEMPTED`` is never a provider response: it exists only for a
caller-imposed overall deadline that ended the run before a target could
be tried, so a partial run can never be reported as a complete one.
"""
from __future__ import annotations
from backend.helper import symbols as sym

import asyncio
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from backend.ai import candidate_pool
from backend.ai.discovery import discover_providers, _get_env, get_provider_info, _PROVIDERS
from backend.ai.model_discovery import (
    fallback_models,
    fetch_models,
    get_last_fetch_source,
    is_chat_capable,
    order_models_for_selector,
    reset_fetch_source,
)
from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.factory import ProviderFactory
from backend.ai.providers.manager.health import classify_rate_limit_scope
from backend.ai.redaction import redact_secrets

logger = logging.getLogger(__name__)

# Bounded diagnostic text: All Results shows ONE short message per failed
# model, so a provider body is never carried through unbounded.
_MAX_ERROR_CHARS = 300

# Bounded concurrency: never spawn an unbounded task explosion. This is the
# ONLY bound on how many models a run tests — every eligible target is
# scheduled, so a catalog of 200 models produces 200 results.
_TEST_CONCURRENCY = int(os.getenv("MODEL_TEST_CONCURRENCY", "4"))
# Cap on discovered models included in the RESPONSE PAYLOAD (per provider).
# Display metadata ONLY — it never bounds which models are TESTED, and never
# bounds the production candidate feed.
_MODELS_IN_RESPONSE = 30

# Fixed vocabulary for the launch source. Anything else is reported as
# ``unknown`` so a log line can never carry caller-supplied text.
_RUN_SOURCES = frozenset({"panel", "http", "maintenance", "unknown"})


def _run_source(source: str | None) -> str:
    value = (source or "").strip().lower()
    return value if value in _RUN_SOURCES else "unknown"


def _new_run_id() -> str:
    """Short, non-secret identifier that ties one run's log lines together."""
    return uuid.uuid4().hex[:12]


def sanitize_error_message(msg: str) -> str:
    """Sanitize error messages to ensure no API keys or credentials leak to UI."""
    return redact_secrets(msg)


def _bounded_error_message(msg: str, limit: int = _MAX_ERROR_CHARS) -> str:
    """One-line, sanitized, bounded provider message for diagnostics."""
    clean = " ".join(sanitize_error_message(msg).split())
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def _model_lookup_evidence(provider_type: str, err_text: str) -> bool:
    """Whether a 404's own details actually name a missing MODEL.

    A bare HTTP 404 proves only that the route did not resolve. Treating it
    as an invalid model turns a wrong endpoint, a base-URL typo or a gateway
    route into a false model verdict, so the body must name a model
    (``models/x is not found``, ``model_not_found``) before that conclusion
    is drawn.
    """
    text = (err_text or "").lower()
    mentions_model = "model" in text or "models/" in text
    missing = (
        "not found" in text
        or "does not exist" in text
        or "unknown model" in text
        or "unsupported model" in text
        or provider_type in ("not_found", "model_not_found")
    )
    return mentions_model and missing


_ORIGIN_BY_STATUS = {
    "INVALID_MODEL": "model_lookup",
    "AUTH_ERROR": "authentication",
    "RATE_LIMITED": "rate_limit",
    "INSUFFICIENT_CREDITS": "quota",
    "TIMEOUT": "timeout",
    "BLOCKED": "content_policy",
    "PROVIDER_ERROR": "provider",
    "UNKNOWN_ERROR": "unknown",
}


def _failure_fields(
    metadata: dict[str, Any],
    status: str,
    response_text: str,
    requested_model: str,
) -> dict[str, Any]:
    """Provider-attributed diagnostics kept beside the classification.

    The status says WHAT the tester concluded; these fields say WHY — the id
    actually requested, the operation/endpoint, the provider's own code and
    status, and one bounded sanitized message. ``error_type`` is never reused
    for the provider's status: a local transport class and a provider verdict
    are different facts.
    """
    provider_message = metadata.get("provider_error_message") or response_text or ""
    return {
        "requested_model": requested_model,
        "provider_error_type": metadata.get("provider_error_type"),
        "provider_error_message": _bounded_error_message(provider_message) or None,
        "provider_error_reasons": [
            _bounded_error_message(reason, 80)
            for reason in (metadata.get("provider_error_reasons") or [])[:5]
            if reason
        ],
        "failure_origin": metadata.get("failure_origin") or _ORIGIN_BY_STATUS.get(status, "unknown"),
        "operation": metadata.get("operation"),
        "api_version": metadata.get("api_version"),
        "endpoint": metadata.get("endpoint"),
    }


def _classify_failure(metadata: dict[str, Any], err_text: str) -> tuple[str, str]:
    """Classify a failed provider response into a deterministic status.

    Returns ``(status, sanitized_error)``. Never exposes API keys.
    """
    http_status = metadata.get("http_status")
    err_type = (metadata.get("error_type", "") or "").lower()
    provider_type = (metadata.get("provider_error_type", "") or "").lower()
    provider_code = str(metadata.get("provider_error_code", "") or "")
    err_lower = (err_text or "").lower()

    if err_type == "timeout" or "timeout" in err_lower or "timed out" in err_lower:
        return "TIMEOUT", "Request timed out"

    if "content_filter" in err_lower or "safety" in err_lower or "recitation" in err_lower or "blocked" in err_lower:
        return "BLOCKED", sanitize_error_message(err_text)

    if http_status in (401, 403):
        return "AUTH_ERROR", sanitize_error_message(err_text)

    if http_status == 429:
        retry_after = metadata.get("retry_after")
        suffix = f" (retry-after: {retry_after}s)" if retry_after else ""
        return "RATE_LIMITED", f"Rate limited by provider{suffix}"

    # 402 or credit/quota/billing signals → INSUFFICIENT_CREDITS
    if (
        http_status == 402
        or provider_code == "402"
        or "insufficient_credits" in provider_type
        or "insufficient" in err_lower
        or "quota" in err_lower
        or "out of credits" in err_lower
        or "billing" in err_lower
        or "not enough credits" in err_lower
    ):
        retry_after = metadata.get("retry_after")
        suffix = f" (retry-after: {retry_after}s)" if retry_after else ""
        return "INSUFFICIENT_CREDITS", f"Insufficient credits/quota{suffix}"

    if http_status == 404:
        if _model_lookup_evidence(provider_type, err_text):
            return "INVALID_MODEL", _bounded_error_message(err_text)
        return "PROVIDER_ERROR", _bounded_error_message(
            f"HTTP 404 from the provider (no model-not-found evidence): {err_text}"
        )

    if provider_type in ("not_found", "model_not_found") and "model" in err_lower:
        return "INVALID_MODEL", _bounded_error_message(err_text)

    if http_status and http_status >= 500:
        return "PROVIDER_ERROR", sanitize_error_message(err_text)

    if provider_type or provider_code or http_status:
        return "PROVIDER_ERROR", sanitize_error_message(err_text)

    return "UNKNOWN_ERROR", sanitize_error_message(err_text or "Request failed without details")


def _not_configured_result(
    provider_name: str, display_name: str, icon: str, model_id: str
) -> dict[str, Any]:
    return {
        "provider": provider_name,
        "display_name": display_name,
        "icon": icon,
        "model": model_id,
        "status": "NOT_CONFIGURED",
        "error": "API key not configured in environment",
        "latency_s": None,
        "http_status": None,
        "retry_after": None,
        "error_type": None,
        "provider_code": None,
        "finish_reason": None,
        "capabilities": [],
    }


def _not_attempted_result(target: dict[str, str]) -> dict[str, Any]:
    """A target the run never reached — explicitly NOT a provider response."""
    return {
        "provider": target.get("provider", "unknown"),
        "display_name": target.get("display_name", "Unknown"),
        "icon": target.get("icon", sym.MEDIA_STICKER),
        "model": target.get("model", "unknown"),
        "status": "NOT_ATTEMPTED",
        "error": "Not attempted — overall diagnostic deadline reached",
        "latency_s": None,
        "http_status": None,
        "retry_after": None,
        "error_type": "not_attempted",
        "provider_code": None,
        "finish_reason": None,
        "capabilities": [],
    }


def _rate_limited_providers(results: list[dict[str, Any]]) -> set[str]:
    """Providers whose sweep hit a non-model-scoped 429."""
    blocked: set[str] = set()
    for item in results:
        if item.get("status") != "RATE_LIMITED":
            continue
        if str(item.get("rate_limit_scope") or "").strip().lower() == "model":
            continue
        provider = str(item.get("provider") or "").strip()
        if provider:
            blocked.add(provider)
    return blocked


def _provider_rate_limited_result(target: dict[str, str]) -> dict[str, Any]:
    """A sibling skipped after a provider-wide rate limit in this sweep."""
    return {
        "provider": target.get("provider", "unknown"),
        "display_name": target.get("display_name", "Unknown"),
        "icon": target.get("icon", sym.MEDIA_STICKER),
        "model": target.get("model", "unknown"),
        "status": "NOT_TESTED",
        "error": "Skipped after a provider-wide rate limit in this sweep",
        "latency_s": None,
        "http_status": None,
        "retry_after": None,
        "error_type": "provider_rate_limited_short_circuit",
        "provider_code": None,
        "finish_reason": None,
        "capabilities": [],
    }


def _auth_short_circuit_result(target: dict[str, str]) -> dict[str, Any]:
    """A target skipped because the provider already rejected its credential.

    This is NOT an AUTH_ERROR for this model: the model was never contacted.
    The first rejected request is the only provider response in the run; the
    remaining models are reported honestly as not attempted.
    """
    return {
        "provider": target.get("provider", "unknown"),
        "display_name": target.get("display_name", "Unknown"),
        "icon": target.get("icon", sym.MEDIA_STICKER),
        "model": target.get("model", "unknown"),
        "status": "NOT_ATTEMPTED",
        "error": (
            "Not attempted — this provider rejected its credential earlier "
            "in the run"
        ),
        "latency_s": None,
        "http_status": None,
        "retry_after": None,
        "error_type": "auth_short_circuit",
        "provider_code": None,
        "finish_reason": None,
        "capabilities": [],
    }


def _unknown_error_result(target: dict[str, str], exc: BaseException) -> dict[str, Any]:
    """One failed target, without letting it cancel the rest of the run."""
    return {
        "provider": target.get("provider", "unknown"),
        "display_name": target.get("display_name", "Unknown"),
        "icon": target.get("icon", sym.MEDIA_STICKER),
        "model": target.get("model", "unknown"),
        "status": "UNKNOWN_ERROR",
        "error": sanitize_error_message(str(exc)),
        "latency_s": None,
        "http_status": None,
        "retry_after": None,
        "error_type": type(exc).__name__,
        "provider_code": None,
        "finish_reason": None,
        "capabilities": [],
    }


async def test_single_model(
    provider_name: str,
    display_name: str,
    icon: str,
    model_id: str,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Test a single model for a provider using isolated test request."""
    # Find provider info in _PROVIDERS
    p_info = next((p for p in _PROVIDERS if p["name"] == provider_name), None)
    if not p_info:
        return {
            "provider": provider_name,
            "display_name": display_name,
            "icon": icon,
            "model": model_id,
            "status": "NOT_CONFIGURED",
            "error": "Provider not recognized in registry",
            "latency_s": None,
            "http_status": None,
            "retry_after": None,
            "error_type": None,
            "provider_code": None,
            "finish_reason": None,
            "capabilities": [],
        }

    api_key = _get_env(p_info["env_vars"])
    if not api_key:
        # Never waste a network request on a provider without a key.
        return _not_configured_result(provider_name, display_name, icon, model_id)

    # The id tested is the id the caller selected, sent verbatim — the same id
    # the runtime would request. Nothing is substituted here, so a retired or
    # unknown id reports as a real failure of THAT model instead of borrowing
    # the result of another one.
    requested_model = model_id
    model_id = (model_id or "").strip()

    base_url = (
        _get_env(p_info["base_url_env"]) if p_info.get("base_url_env") else ""
    ) or p_info.get("default_base_url", "")

    config = ProviderConfig(
        provider_name=provider_name,
        base_url=base_url,
        api_key=api_key,
        default_model=model_id,
        temperature=0.0,
        max_tokens=5,
        timeout=int(timeout),
        retry_count=0,  # Fast fail for diagnostic test
        enabled=True,
    )

    provider_inst = None
    t0 = time.perf_counter()
    try:
        provider_inst = ProviderFactory.create_provider(provider_name, config)
        response = await asyncio.wait_for(
            provider_inst.chat(
                [{"role": "user", "content": "ping"}], model=model_id
            ),
            timeout=timeout,
        )
        latency_s = round(time.perf_counter() - t0, 2)

        metadata = response.metadata or {}
        finish_reason = metadata.get("finish_reason")

        if response.success:
            return {
                "provider": provider_name,
                "display_name": display_name,
                "icon": icon,
                "model": model_id,
                "requested_model": requested_model,
                "status": "AVAILABLE",
                "error": None,
                "latency_s": latency_s,
                "http_status": 200,
                "retry_after": None,
                "error_type": None,
                "provider_code": None,
                "finish_reason": finish_reason,
                "capabilities": [],
            }

        # Failure handling
        http_status = metadata.get("http_status")
        err_text = response.text or "Request failed"
        status, clean_err = _classify_failure(metadata, err_text)
        rate_limit_scope = (
            classify_rate_limit_scope(metadata, model_id)
            if status == "RATE_LIMITED"
            else None
        )

        return {
            "provider": provider_name,
            "display_name": display_name,
            "icon": icon,
            "model": model_id,
            **_failure_fields(metadata, status, err_text, requested_model),
            "status": status,
            "error": clean_err,
            "latency_s": latency_s,
            "http_status": http_status,
            "retry_after": metadata.get("retry_after"),
            "rate_limit_scope": rate_limit_scope,
            "error_type": metadata.get("error_type") or metadata.get("failure_type"),
            "provider_code": metadata.get("provider_error_code"),
            "finish_reason": finish_reason,
            "capabilities": [],
        }

    except asyncio.TimeoutError:
        latency_s = round(time.perf_counter() - t0, 2)
        return {
            "provider": provider_name,
            "display_name": display_name,
            "icon": icon,
            "model": model_id,
            "requested_model": requested_model,
            "provider_error_type": None,
            "provider_error_message": None,
            "failure_origin": "timeout",
            "operation": None,
            "api_version": None,
            "endpoint": None,
            "status": "TIMEOUT",
            "error": f"Request timed out after {timeout}s",
            "latency_s": latency_s,
            "http_status": None,
            "retry_after": None,
            "error_type": "timeout",
            "provider_code": None,
            "finish_reason": None,
            "capabilities": [],
        }
    except Exception as exc:
        latency_s = round(time.perf_counter() - t0, 2)
        clean_err = sanitize_error_message(str(exc))
        return {
            "provider": provider_name,
            "display_name": display_name,
            "icon": icon,
            "model": model_id,
            "requested_model": requested_model,
            "provider_error_type": None,
            "provider_error_message": None,
            "failure_origin": "unknown",
            "operation": None,
            "api_version": None,
            "endpoint": None,
            "status": "UNKNOWN_ERROR",
            "error": clean_err,
            "latency_s": latency_s,
            "http_status": None,
            "retry_after": None,
            "error_type": type(exc).__name__,
            "provider_code": None,
            "finish_reason": None,
            "capabilities": [],
        }
    finally:
        if provider_inst:
            try:
                provider_inst.shutdown()
            except Exception:
                pass


test_single_model.__test__ = False  # Tell pytest not to collect this as a test function


async def _build_targets(
    providers_status: list[Any],
    active_config: dict[str, Any] | None = None,
    *,
    catalogs: dict[str, list[Any]] | None = None,
    skip_providers: set[str] | None = None,
    skip_pairs: set[tuple[str, str]] | None = None,
) -> tuple[list[dict[str, str]], list[dict[str, Any]], dict[str, list[Any]]]:
    """Select every chat-capable model of every chat provider.

    Returns ``(targets, discovered_models, complete_models)`` where:
      - ``targets`` is the flat list of (provider, display_name, icon,
        model) to test — the COMPLETE eligible set
      - ``discovered_models`` is the display-capped model list for the
        response payload (``_MODELS_IN_RESPONSE`` per provider)
      - ``complete_models`` is the complete chat-capable ModelInfo list per
        provider — the production candidate feed

    Selection depends on the catalogs ALONE: the owner's active
    provider/model is never read here, so the same catalogs always produce
    the same target set. Per provider:
      * API key present → the live discovery result, falling back to the
        centralized catalog when it is empty or has nothing usable;
      * no API key → that same centralized catalog, with NO request.

    A missing key therefore removes neither the provider nor its models from
    the diagnosis: they are scheduled and answer NOT_CONFIGURED without any
    client construction or network call. Provider defaults that are not
    members of the applicable catalog are never invented as targets, and a
    (provider, model) pair is scheduled at most once.

    Nothing truncates the target list — no global budget, no per-provider
    cap, no slice, no priority queue. Only ``_TEST_CONCURRENCY`` bounds how
    many run at once and the per-model timeout bounds each one.

    ``active_config`` is accepted for call-site compatibility and IGNORED: it
    is never read, so the selection cannot add, remove or reorder a target.
    """
    _ = active_config
    targets: list[dict[str, str]] = []
    discovered_models: list[dict[str, Any]] = []
    complete_models: dict[str, list[Any]] = {}
    seen_pairs: set[tuple[str, str]] = set()

    for p in providers_status:
        if p.capability_kind != "chat":
            continue
        if skip_providers and p.name in skip_providers:
            complete_models[p.name] = []
            continue
        base = {"provider": p.name, "display_name": p.display_name, "icon": p.icon}

        models: list[Any] = []
        discovery_source = ""
        if catalogs is not None and p.name in catalogs:
            models = list(catalogs.get(p.name) or [])
            discovery_source = "maintenance"
        elif p.has_key:
            info = get_provider_info(p.name) or {}
            api_key = _get_env(info.get("env_vars", []))
            base_url = p.base_url or info.get("default_base_url", "")
            if api_key:
                try:
                    # Provenance of THIS fetch only: an earlier provider's
                    # source must never be inherited.
                    reset_fetch_source(p.name)
                    models = await fetch_models(
                        p.name, api_key, base_url, force_refresh=True
                    )
                    discovery_source = get_last_fetch_source(p.name)
                except Exception as exc:
                    logger.warning("Model discovery failed for %s: %s", p.name, exc)
                    models = []
                    discovery_source = "fallback"

        if not models:
            # No key, or a discovery result with nothing usable: the ONE
            # centralized catalog. A provider default that is not a catalog
            # member is never added as a phantom model.
            models = fallback_models(p.name)
            discovery_source = discovery_source or "fallback"

        logger.debug(
            "Test Modules catalog for %s: %s (%d models)",
            p.name, discovery_source or "unknown", len(models),
        )

        # COMPLETE feed: every chat-capable model of this catalog, uncapped
        # and deduped — never sliced by the display limit below.
        full: list[Any] = []
        seen_full: set[str] = set()
        for m in models:
            model_id = (m.id or "").strip()
            if not model_id or model_id in seen_full or not is_chat_capable(model_id):
                continue
            seen_full.add(model_id)
            full.append(m)
        complete_models[p.name] = full

        # FREE-FIRST ordering, using the SAME deterministic selector order
        # the model picker already applies, so a genuinely-free catalog is
        # both visible and tested first as a matter of ordering only — never
        # of truncation. The provider's default is then moved to the front IF
        # it is a real member of this catalog (order only, never an addition).
        ordered = order_models_for_selector(full)
        default_model = (p.default_model or "").strip()
        if default_model and any((m.id or "").strip() == default_model for m in ordered):
            ordered = sorted(
                ordered, key=lambda m: 0 if (m.id or "").strip() == default_model else 1
            )

        for m in ordered[: _MODELS_IN_RESPONSE]:
            # Response payload list must contain only chat-capable models.
            discovered_models.append(m.__dict__)

        for m in ordered:
            model_id = (m.id or "").strip()
            if not model_id:
                continue
            pair = (p.name, model_id)
            if pair in seen_pairs:
                continue
            if skip_pairs and pair in skip_pairs:
                continue
            seen_pairs.add(pair)
            targets.append({**base, "model": model_id})

    return targets, discovered_models, complete_models


async def _run_test_with_semaphore(
    sem: asyncio.Semaphore,
    target: dict[str, str],
    per_model_timeout: float,
    auth_blocked: set[str] | None = None,
    provider_sem: asyncio.Semaphore | None = None,
):
    async with sem:
        provider = target["provider"]
        if auth_blocked is not None and provider in auth_blocked:
            return _auth_short_circuit_result(target)
        if provider_sem is not None:
            async with provider_sem:
                result = await test_single_model(
                    provider,
                    target["display_name"],
                    target["icon"],
                    target["model"],
                    timeout=per_model_timeout,
                )
        else:
            result = await test_single_model(
                provider,
                target["display_name"],
                target["icon"],
                target["model"],
                timeout=per_model_timeout,
            )
        if auth_blocked is not None and result.get("status") == "AUTH_ERROR":
            auth_blocked.add(provider)
        return result


async def _run_targets_bounded(
    targets: list[dict[str, str]],
    per_model_timeout: float,
    overall_timeout: float | None,
    auth_blocked: set[str],
    on_result=None,
    per_provider_concurrency: int | None = None,
) -> tuple[list[dict[str, Any] | None], bool]:
    """Run every target with a FIXED number of worker tasks.

    The previous fan-out created one task per catalog model, so a large
    catalog put hundreds of waiting tasks on the loop at once. Workers pull
    the next target only when they are free; the result list keeps the
    original target order. A provider that returns AUTH_ERROR is added to
    ``auth_blocked`` and its remaining targets are skipped before any
    provider instance is created.
    """
    results: list[dict[str, Any] | None] = [None] * len(targets)
    if not targets:
        return results, False

    concurrency = max(1, min(_TEST_CONCURRENCY, len(targets)))
    sem = asyncio.Semaphore(concurrency)
    provider_sems: dict[str, asyncio.Semaphore] = {}
    if per_provider_concurrency is not None:
        provider_limit = max(1, int(per_provider_concurrency))
        for target in targets:
            name = target["provider"]
            if name not in provider_sems:
                provider_sems[name] = asyncio.Semaphore(provider_limit)
    rate_limited_providers: set[str] = set()
    next_index = 0
    index_lock = asyncio.Lock()

    async def worker() -> None:
        nonlocal next_index
        while True:
            async with index_lock:
                if next_index >= len(targets):
                    return
                index = next_index
                next_index += 1
            target = targets[index]
            provider = target["provider"]
            if provider in rate_limited_providers:
                item = _provider_rate_limited_result(target)
            else:
                try:
                    item = await _run_test_with_semaphore(
                        sem, target, per_model_timeout, auth_blocked,
                        provider_sems.get(provider),
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    item = _unknown_error_result(target, exc)
                if (
                    item.get("status") == "RATE_LIMITED"
                    and item.get("rate_limit_scope") != "model"
                ):
                    # Provider/account limits (and an unproven ambiguous 429)
                    # stop every remaining model of this provider in this
                    # sweep. A model-scoped 429 does not block its siblings.
                    rate_limited_providers.add(provider)
            results[index] = item
            if on_result is not None:
                await on_result(item)

    workers = [
        asyncio.create_task(worker(), name=f"model-test-worker:{index}")
        for index in range(concurrency)
    ]
    try:
        _done, pending = await asyncio.wait(workers, timeout=overall_timeout)
    except asyncio.CancelledError:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    return results, bool(pending)


def annotate_is_free(
    results: list[dict[str, Any]],
    complete_models: dict[str, list[Any]],
    providers_status: list[Any],
) -> None:
    """Tag every result with authoritative free/paid metadata (in place).

    ``is_free`` comes ONLY from discovery pricing metadata (the provider
    reports $0 prompt AND $0 completion) — a model name containing "free"
    never sets it. A model with no metadata is reported as not-free rather
    than guessed.
    """
    free_pairs = {
        (p.name, m.id)
        for p in providers_status
        for m in complete_models.get(p.name, [])
        if getattr(m, "is_free", False)
    }
    for item in results:
        item["is_free"] = (item.get("provider"), item.get("model")) in free_pairs


def proven_usable_candidates(
    results: list[dict[str, Any]],
    complete_models: dict[str, list[Any]],
    providers_status: list[Any],
    *,
    include_configured: bool = False,
) -> dict[str, list[str]]:
    """Map provider -> model ids PROVEN AVAILABLE by this diagnostic run.

    Production eligibility is a Test Modules RESULT, never a discovery
    side effect: only live ``status == "AVAILABLE"`` qualifies. An untested
    model or a failed one is never silently equivalent to a usable model.
    Ordering reuses the same deterministic free-first selector order; ids
    without discovery metadata keep a stable trailing alphabetical order.
    Each provider's configured/default model is dropped because the router
    already tries it first. Dummy is never a candidate.
    """
    usable: dict[str, list[str]] = {}
    for item in results:
        # A CACHED result is a stored diagnostic record, never live proof: it
        # may never arm the production pool on the strength of a cache read.
        if item.get("cached"):
            continue
        if item.get("status") != "AVAILABLE":
            continue
        provider = str(item.get("provider") or "")
        model = str(item.get("model") or "")
        if not provider or not model or provider == "dummy":
            continue
        bucket = usable.setdefault(provider, [])
        if model not in bucket:
            bucket.append(model)

    configured = {
        p.name: (p.default_model or "").strip() for p in providers_status
    }
    feed: dict[str, list[str]] = {}
    for provider, ids in usable.items():
        infos = complete_models.get(provider, [])
        known = {m.id for m in infos}
        ordered = [
            m.id for m in order_models_for_selector(infos) if m.id in ids
        ]
        leftover = sorted(i for i in ids if i not in known)
        default_model = configured.get(provider, "")
        feed[provider] = [
            mid for mid in (ordered + leftover)
            if mid and (include_configured or mid != default_model)
        ]
    return feed


def _feed_production_candidates(
    results: list[dict[str, Any]],
    complete_models: dict[str, list[Any]],
    providers_status: list[Any],
    *,
    partial: bool = False,
    preserve_providers: set[str] | None = None,
) -> dict[str, list[str]] | None:
    """Publish the AVAILABLE test results to the runtime model-level pool.

    The pool is the EXISTING ProviderManager contract
    (``set_model_candidates``) — runtime-owned, never scraped from rendered
    text — so a proven model is eligible whether or not the Test Modules
    panel is open, and the manager's own health/cooldown/quarantine rules
    still decide runtime use. A provider with no AVAILABLE model gets an
    empty candidate list (never the raw discovery set). Dummy is skipped.

    A PARTIAL run (overall timeout / cancellation / interruption) publishes
    nothing: its incomplete result set must not replace a complete pool with a
    shorter one. Returns the exact feed published (including empty providers so
    the durable restore can clear them), or ``None`` when nothing was published.
    """
    if partial:
        logger.info("CANDIDATE_POOL_SKIPPED reason=partial_run")
        return None
    try:
        from backend.ai.engine.engine import get_engine

        feed = proven_usable_candidates(results, complete_models, providers_status)
        all_available = proven_usable_candidates(
            results, complete_models, providers_status, include_configured=True,
        )
        pm = get_engine().provider_manager
        tested_setter = getattr(pm, "replace_tested_models", None)
        if callable(tested_setter):
            tested_setter(all_available)
        published: dict[str, list[str]] = {}
        for p in providers_status:
            if p.capability_kind != "chat" or not p.has_key or p.name == "dummy":
                continue
            if (
                preserve_providers
                and p.name in preserve_providers
                and hasattr(pm, "get_model_candidates")
            ):
                existing = pm.get_model_candidates(p.name)
                published[p.name] = list(existing)
                pm.set_model_candidates(p.name, published[p.name])
                continue
            published[p.name] = list(feed.get(p.name, []))
            pm.set_model_candidates(p.name, published[p.name])
        for provider, models in feed.items():
            if provider in published or provider == "dummy":
                continue
            published[provider] = list(models)
            pm.set_model_candidates(provider, published[provider])
        return published
    except Exception as exc:
        logger.warning("Candidate-pool feed skipped: %s", exc)
        return None


async def test_all_models(
    owner_id: int = 0,
    per_model_timeout: float = 8.0,
    overall_timeout: float | None = None,
    global_budget: int | None = None,
    source: str = "unknown",
    *,
    providers_status: list[Any] | None = None,
    catalogs: dict[str, list[Any]] | None = None,
    skip_providers: set[str] | None = None,
    skip_pairs: set[tuple[str, str]] | None = None,
    preserve_providers: set[str] | None = None,
    per_provider_concurrency: int | None = None,
    publish_candidates: bool = True,
) -> dict[str, Any]:
    """Test every chat-capable model of every chat provider.

    - Every eligible target is scheduled (no budget/cap/slice).
    - Concurrent, bounded (semaphore) execution with per-model timeouts.
    - One provider failure never aborts testing of other providers.
    - ``overall_timeout`` defaults to None (run to completion). A caller that
      imposes one gets every unreached target as ``NOT_ATTEMPTED`` — never as
      a provider response — and ``partial=True``.
    - ``global_budget`` is accepted for call-site compatibility and IGNORED:
      it no longer truncates the target list.
    """
    _ = global_budget  # deliberately unused: complete coverage
    run_id = _new_run_id()
    run_source = _run_source(source)
    started = time.monotonic()
    logger.info("MODEL_TEST_RUN_START run_id=%s source=%s", run_id, run_source)
    if providers_status is None:
        providers_status = await discover_providers(force_refresh=True)

    build_kwargs: dict[str, Any] = {}
    if catalogs is not None:
        build_kwargs["catalogs"] = catalogs
    if skip_providers is not None:
        build_kwargs["skip_providers"] = skip_providers
    if skip_pairs is not None:
        build_kwargs["skip_pairs"] = skip_pairs
    targets, discovered_models, complete_models = await _build_targets(
        providers_status, **build_kwargs,
    )

    auth_blocked: set[str] = set()
    run_kwargs: dict[str, Any] = {}
    if per_provider_concurrency is not None:
        run_kwargs["per_provider_concurrency"] = per_provider_concurrency
    by_index, partial = await _run_targets_bounded(
        targets, per_model_timeout, overall_timeout, auth_blocked, **run_kwargs,
    )
    tested_at = datetime.now(timezone.utc).isoformat()

    results: list[dict[str, Any]] = []
    for index, target in enumerate(targets):
        item = by_index[index]
        if item is None:
            # Cancelled before it ran: report it as unattempted, never as a
            # provider TIMEOUT (the provider was never asked).
            item = _not_attempted_result(target)
        item.setdefault("tested_at", tested_at)
        results.append(item)
        # DEBUG keeps a per-model trail without flooding the stream: this
        # diagnostic path calls the provider DIRECTLY (no ProviderManager),
        # so its own attempt outcome is the only evidence it produces.
        logger.debug(
            "MODEL_TEST_RESULT provider=%s model=%s status=%s "
            "http_status=%s latency_s=%s error_type=%s",
            item.get("provider"), item.get("model"), item.get("status"),
            item.get("http_status"), item.get("latency_s"),
            item.get("error_type"),
        )

    annotate_is_free(results, complete_models, providers_status)
    if publish_candidates:
        effective_preserve = set(preserve_providers or ()) | _rate_limited_providers(results)
        feed = _feed_production_candidates(
            results, complete_models, providers_status, partial=partial,
            preserve_providers=effective_preserve,
        )
        if feed is not None:
            # Persist only a COMPLETE feed; a partial run already refused above.
            all_available = proven_usable_candidates(
                results, complete_models, providers_status, include_configured=True,
            )
            await candidate_pool.publish(feed, tested_available=all_available)

    summary = _build_summary(results, len(discovered_models))
    logger.info(
        "MODEL_TEST_COMPLETE run_id=%s source=%s targets=%d tested=%d "
        "failed=%d auth_skipped=%d deadline_skipped=%d partial=%s "
        "duration_s=%.1f",
        run_id, run_source, summary.get("total", 0), summary.get("tested", 0),
        summary.get("failed", 0), summary.get("auth_short_circuit", 0),
        summary.get("deadline_not_attempted", 0), partial,
        time.monotonic() - started,
    )

    return {
        "success": True,
        "tested_at": tested_at,
        "partial": partial,
        "providers": [p.__dict__ for p in providers_status],
        "models": discovered_models,
        "results": results,
        "summary": summary,
    }


def _build_summary(results: list[dict[str, Any]], discovered_count: int) -> dict[str, int]:
    """Deterministic summary buckets (keeps legacy keys for compat)."""
    summary: dict[str, int] = {
        "total": len(results),
        "available": 0,
        "unavailable": 0,
        "error": 0,
        "timeout": 0,
        "not_configured": 0,
        "not_tested": 0,
        "not_attempted": 0,
        "auth_short_circuit": 0,
        "deadline_not_attempted": 0,
        "discovered": discovered_count,
        "tested": 0,
        "failed": 0,
        "rate_limited": 0,
        "invalid": 0,
        "insufficient_credits": 0,
        "blocked": 0,
        "auth_error": 0,
        "provider_error": 0,
        "unknown_error": 0,
    }

    for res in results:
        status = res.get("status", "UNKNOWN_ERROR")
        if status == "AVAILABLE":
            summary["available"] += 1
        elif status == "NOT_CONFIGURED":
            summary["not_configured"] += 1
        elif status == "NOT_ATTEMPTED":
            summary["not_attempted"] += 1
            if res.get("error_type") == "auth_short_circuit":
                summary["auth_short_circuit"] += 1
            else:
                summary["deadline_not_attempted"] += 1
        elif status == "NOT_TESTED":
            summary["not_tested"] += 1
        elif status == "TIMEOUT":
            summary["timeout"] += 1
            summary["error"] += 1
        elif status == "INVALID_MODEL":
            summary["unavailable"] += 1
            summary["invalid"] += 1
        elif status == "BLOCKED":
            summary["unavailable"] += 1
            summary["blocked"] += 1
        elif status == "AUTH_ERROR":
            summary["error"] += 1
            summary["auth_error"] += 1
        elif status == "RATE_LIMITED":
            summary["error"] += 1
            summary["rate_limited"] += 1
        elif status == "INSUFFICIENT_CREDITS":
            summary["error"] += 1
            summary["insufficient_credits"] += 1
        elif status == "PROVIDER_ERROR":
            summary["error"] += 1
            summary["provider_error"] += 1
        else:  # UNKNOWN_ERROR / ERROR / anything else
            summary["error"] += 1
            summary["unknown_error"] += 1

    summary["tested"] = (
        summary["total"]
        - summary["not_configured"]
        - summary["not_attempted"]
        - summary["not_tested"]
    )
    summary["failed"] = summary["unavailable"] + summary["error"] + summary["timeout"]
    return summary


test_all_models.__test__ = False  # Tell pytest not to collect this as a test function


async def test_all_models_streaming(
    owner_id: int = 0,
    per_model_timeout: float = 8.0,
    overall_timeout: float | None = None,
    global_budget: int | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    on_result: Callable[[dict[str, Any]], None] | None = None,
    source: str = "unknown",
    *,
    providers_status: list[Any] | None = None,
    catalogs: dict[str, list[Any]] | None = None,
    skip_providers: set[str] | None = None,
    skip_pairs: set[tuple[str, str]] | None = None,
    preserve_providers: set[str] | None = None,
    per_provider_concurrency: int | None = None,
    publish_candidates: bool = True,
) -> dict[str, Any]:
    """Streaming twin of ``test_all_models`` (same targets, same results).

    Identical discovery, target selection, bounded concurrency, per-model
    timeout, overall-timeout semantics and result shape as the batch runner —
    the only difference is that ``on_progress`` fires after every completion
    and ``on_result`` after every result. The two paths therefore always
    cover the same models; a run cannot be complete in one and truncated in
    the other. ``global_budget`` is accepted and IGNORED.
    """
    _ = global_budget  # deliberately unused: complete coverage
    run_id = _new_run_id()
    run_source = _run_source(source)
    started = time.monotonic()
    logger.info("MODEL_TEST_RUN_START run_id=%s source=%s", run_id, run_source)
    if providers_status is None:
        providers_status = await discover_providers(force_refresh=True)

    build_kwargs: dict[str, Any] = {}
    if catalogs is not None:
        build_kwargs["catalogs"] = catalogs
    if skip_providers is not None:
        build_kwargs["skip_providers"] = skip_providers
    if skip_pairs is not None:
        build_kwargs["skip_pairs"] = skip_pairs
    targets, discovered_models, complete_models = await _build_targets(
        providers_status, **build_kwargs,
    )

    total = len(targets)
    completed = 0

    async def _note(item: dict[str, Any]) -> dict[str, Any]:
        nonlocal completed
        completed += 1
        item = dict(item)
        item.setdefault("tested_at", datetime.now(timezone.utc).isoformat())
        if on_result is not None:
            try:
                on_result(item)
            except Exception:
                logger.exception("on_result callback failed")
        if on_progress is not None:
            try:
                on_progress(completed, total)
            except Exception:
                logger.exception("on_progress callback failed")
        return item

    if not targets:
        summary = _build_summary([], len(discovered_models))
        logger.info(
            "MODEL_TEST_COMPLETE run_id=%s source=%s targets=0 tested=0 "
            "failed=0 auth_skipped=0 deadline_skipped=0 partial=False "
            "duration_s=%.1f",
            run_id, run_source, time.monotonic() - started,
        )
        return {
            "success": True,
            "tested_at": datetime.now(timezone.utc).isoformat(),
            "partial": False,
            "providers": [p.__dict__ for p in providers_status],
            "models": discovered_models,
            "results": [],
            "summary": summary,
        }

    auth_blocked: set[str] = set()
    run_kwargs: dict[str, Any] = {}
    if per_provider_concurrency is not None:
        run_kwargs["per_provider_concurrency"] = per_provider_concurrency
    by_index, partial = await _run_targets_bounded(
        targets, per_model_timeout, overall_timeout, auth_blocked, on_result=_note,
        **run_kwargs,
    )

    results: list[dict[str, Any]] = []
    for index, target in enumerate(targets):
        item = by_index[index]
        if item is None:
            item = await _note(_not_attempted_result(target))
        results.append(item)

    # Only AFTER the run do we know which (provider, model) pairs are usable.
    # Discovery alone never arms the production pool: the candidate set is
    # the AVAILABLE test result (free-first, configured model excluded),
    # published through the existing ProviderManager contract. The response
    # payload cap and the diagnostic budget bound TEST EXECUTION and DISPLAY
    # only — never this feed.
    annotate_is_free(results, complete_models, providers_status)
    if publish_candidates:
        effective_preserve = set(preserve_providers or ()) | _rate_limited_providers(results)
        feed = _feed_production_candidates(
            results, complete_models, providers_status, partial=partial,
            preserve_providers=effective_preserve,
        )
        if feed is not None:
            # Persist only a COMPLETE feed; a partial run already refused above.
            all_available = proven_usable_candidates(
                results, complete_models, providers_status, include_configured=True,
            )
            await candidate_pool.publish(feed, tested_available=all_available)

    summary = _build_summary(results, len(discovered_models))
    logger.info(
        "MODEL_TEST_COMPLETE run_id=%s source=%s targets=%d tested=%d "
        "failed=%d auth_skipped=%d deadline_skipped=%d partial=%s "
        "duration_s=%.1f",
        run_id, run_source, summary.get("total", 0), summary.get("tested", 0),
        summary.get("failed", 0), summary.get("auth_short_circuit", 0),
        summary.get("deadline_not_attempted", 0), partial,
        time.monotonic() - started,
    )
    return {
        "success": True,
        "tested_at": datetime.now(timezone.utc).isoformat(),
        "partial": partial,
        "providers": [p.__dict__ for p in providers_status],
        "models": discovered_models,
        "results": results,
        "summary": summary,
    }
