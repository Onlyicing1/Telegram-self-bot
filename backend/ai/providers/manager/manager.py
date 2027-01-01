"""
ProviderManager — the sole intermediary between the AI Engine and
the provider layer.

The Conversation Manager, Dispatcher, and Prompt Builder NEVER call
a provider directly. They call ``ProviderManager.chat()`` and receive
a ``ProviderResponse``. The manager:

  1. Gets the active provider from the registry.
  2. Validates it (health + enabled).
  3. If unhealthy → uses the next eligible REAL provider.
  4. Calls ``provider.chat()`` inside a guarded await.
  5. If the call crashes OR returns ``success=False`` (429/500/quota/
     invalid request/...), every other eligible REAL candidate is tried.
     Exhaustion returns an honest failure response built by the manager —
     the Dummy provider is NEVER selected, never a terminal fallback, and
     never a fake success.
  6. Records latency + success/failure in per-provider metrics.

The manager also exposes:
  - ``set_model_candidates(p, models)`` → discovery-fed extra candidate models
  - ``switch_provider(name)``  → switch the active provider
  - ``register_provider(p)``   → add a new provider at runtime
  - ``unregister_provider(name)``→ remove a provider
  - ``get_active_name()``      → current provider name
  - ``list_providers()``       → all registered names
  - ``provider_health(name)``  → health dict
  - ``metrics_snapshot()``     → all provider metrics
  - ``capabilities(name)``     → ProviderCapabilities for a provider
  - ``get_provider_config(name)`` → ProviderConfig for a provider
  - ``update_provider_config(name, field, value)`` → update + validate
  - ``reset_provider_config(name)`` → reset to defaults
  - ``validate_provider(name)`` → ValidationResult
  - ``export_configs()``       → all configs as dicts

The manager never crashes. Every exception is caught and converted
into a fallback response.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import replace
from typing import Any, Iterator

from backend.ai.providers.base.config import ProviderConfig
from backend.ai.providers.base.contract import BaseProvider, ProviderResponse
from backend.ai.providers.base.exceptions import ProviderUnavailable
from backend.ai.providers.manager.config_manager import ProviderConfigManager
from backend.ai.providers.manager.health import (
    AUTH_FAILURES,
    DEFAULT_COOLDOWN_SECONDS,
    FAILURE_PENALTIES,
    RETRYABLE_FAILURES,
    ProviderHealthTracker,
    ProviderHealthState,
    classify_rate_limit_scope,
    is_tool_capability_rejection,
    request_exceeds_rate_limit,
)
from backend.ai.providers.manager.metrics import ProviderMetricsRegistry
from backend.ai.providers.registry.registry import ProviderRegistry
from backend.ai.task_trace import bound_text, task_trace
from backend.runtime.operation_watchdog import guarded_await

logger = logging.getLogger(__name__)

_PROVIDER_RPC_TIMEOUT = 30.0
_MAX_RETRIES = 1
_RETRY_BACKOFF_SECONDS = 1.0
# A rate limit is only worth waiting out when the provider's own Retry-After
# is short enough that waiting beats failing over to another provider.
_RATE_LIMIT_MAX_WAIT_SECONDS = 5.0
_DEFAULT_CONCURRENCY = 4
_PROVIDER_CONCURRENCY: dict[str, int] = {"zai": 2}
_MODEL_UNAVAILABLE_TTL = 3600.0
#: A model proved to reject tool calling stays out of tool-requiring pools for
#: this long. It is evidence about ONE model and never disables the provider.
_TOOL_INCOMPATIBLE_TTL = 3600.0
_TOOL_INCOMPATIBLE_MAX = 256
#: HTTP 413 is a request-size rejection (context window), a different category
#: from a token-per-minute budget: only the pair is marked, never the provider.
_REQUEST_TOO_LARGE_STATUS = 413
#: Shared Model Testing candidates appended after a manual route's primary
#: are capped per request. Bounded fan-out: Automatic Fallback uses the shared
#: AVAILABLE pool, but never tries every tested model.
_MAX_SHARED_ROUTING_CANDIDATES = 3
#: Distinct models of ONE provider failing inside this window is provider
#: evidence, not a model-specific problem.
_PROVIDER_OUTAGE_WINDOW = 60.0
#: How many distinct failing models it takes to open the provider circuit.
_PROVIDER_OUTAGE_MODELS = 3


class _AmbiguityProbe:
    """Per-``chat()`` budget: ONE ambiguous-429 sibling probe per provider.

    Created at the top of a single ``chat()`` invocation and never stored on
    the manager, so it can never become a global counter, a permanent provider
    flag or a sticky session restriction. A new invocation starts with an
    empty budget and is still bounded by the cooldowns previous invocations
    established.
    """

    __slots__ = ("_used",)

    def __init__(self) -> None:
        self._used: set[str] = set()

    def consume(self, provider: str) -> bool:
        """Claim the provider's ONE probe; False when it was already spent."""
        if provider in self._used:
            return False
        self._used.add(provider)
        return True


class ProviderManager:
    """Manages provider lifecycle, routing, fallback, and metrics.

    The manager is the ONLY object that calls ``provider.chat()``.
    All other layers call ``manager.chat()``.
    """

    __slots__ = (
        "_registry", "_metrics", "_config_mgr", "_fallback_chain", "_health",
        "_unavailable_models", "_model_candidates", "_tested_available",
        "_provider_model_failures", "_tool_incompatible_models",
        "_fallback_settings",
    )

    def __init__(self, registry: ProviderRegistry | None = None) -> None:
        self._registry = registry or ProviderRegistry()
        self._metrics = ProviderMetricsRegistry()
        self._config_mgr = ProviderConfigManager()
        self._fallback_chain: list[str] = []
        try:
            from backend.ai.fallback_settings import current as _fallback_settings_current
            self._fallback_settings = _fallback_settings_current()
        except Exception:
            self._fallback_settings = {
                "enabled": True,
                "failure_threshold": 5,
                "quarantine_seconds": 600,
            }
        self._health = ProviderHealthTracker(
            default_concurrency=_DEFAULT_CONCURRENCY,
            concurrency_overrides=_PROVIDER_CONCURRENCY,
            failure_threshold=self._fallback_settings.get("failure_threshold"),
            quarantine_seconds=float(self._fallback_settings.get("quarantine_seconds", 600)),
        )
        self._unavailable_models: dict[tuple[str, str], float] = {}
        # (provider, model) pairs proved to reject tool calling, with the
        # monotonic instant the proof expires. Consulted ONLY when the request
        # needs tools, so a model stays usable for plain chat.
        self._tool_incompatible_models: dict[tuple[str, str], float] = {}
        self._model_candidates: dict[str, list[str]] = {}
        # Complete Model Testing AVAILABLE evidence (including a provider's
        # configured primary, which the routing candidate feed excludes because
        # the router already tries it first). Read-only eligibility input for
        # bounded large-context work; never a second router.
        self._tested_available: dict[str, list[str]] = {}
        # Which DIFFERENT models of one provider failed recently — the
        # evidence that turns model-level failures into a provider outage.
        self._provider_model_failures: dict[str, dict[str, float]] = {}
        self._load_env_fallback_chain()

    # ── Public API ──

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        attempted_candidates: Any = None,
        **kwargs: Any,
    ) -> ProviderResponse:
        """Route a request through the provider mesh. Never raises.

        Eligible candidates (the active provider first, then the configured
        fallback chain, then any other registered provider) are scored by
        capability match, health, and recent reliability, and tried in score
        order until one succeeds. The pool is MODEL-level: every eligible
        provider contributes its configured model first, then its discovery-
        fed candidate models (free-first ordering), so a dead (provider,
        model) pair fails over to the next MODEL candidate, not just the
        next provider. Skipped and failed candidates are recorded in a
        failure matrix attached to the returned response metadata so the
        full routing decision is observable without exposing secrets.

        A successful fallback response carries ``fallback`` / ``fallback_from``
        / ``fallback_to`` metadata. Each candidate is given at most ONE
        immediate retry for transient errors and is marked cooling_down,
        quarantined, or disabled on failure so a dead provider is never
        retried forever.

        ``attempted_candidates`` is the caller's execution-scoped attempt log
        (``{provider, model, ...}`` entries, or ``(provider, model)`` pairs).
        Those exact pairs are excluded from THIS invocation's pool, so a
        caller that owns a multi-round execution (e.g. a Taskloom occurrence
        regenerating invalid output) never asks a failed model again merely
        because a new round started. The manager still owns selection: the
        caller supplies history, never an order or a fallback policy.
        """
        # Per-task routing is a REQUEST preference, never a provider argument:
        # it is read here and removed before any adapter sees the kwargs, so a
        # provider can never receive (or be configured by) task data.
        routing = kwargs.pop("routing", None)
        routing, routing_error = self._task_routing(routing)
        auto_fallback_enabled = bool(self._fallback_settings.get("enabled", True))
        if routing_error:
            return ProviderResponse(
                text=routing_error,
                provider_name="",
                success=False,
                metadata={"reason": "invalid_model_routing"},
            )
        needs_tools = bool(kwargs.get("tools"))
        needs_json = bool(kwargs.get("response_format"))
        excluded = self._normalize_exclusions(attempted_candidates)
        # Dummy is never a production candidate — filter it out of the
        # enumeration before ANY routing decision (even when a test/registry
        # registers it or it is the active name).
        provider_candidates = [
            (n, p) for n, p in self._ordered_candidates(include_all=True)
            if n != "dummy"
        ]

        # Terminal case: no real provider configured — the manager builds
        # the honest "not configured" failure itself; Dummy is NEVER the
        # production answer.
        if not provider_candidates:
            logger.warning("ProviderManager: no real provider configured")
            response = ProviderResponse(
                text="AI is not configured. Set an API key for a supported provider to enable AI.",
                provider_name="",
                success=False,
                metadata={"reason": "no_provider_configured"},
            )
            if routing is not None:
                response = self._with_routing_evidence(response, routing, [])
            return response

        first = provider_candidates[0][0] if provider_candidates else ""
        matrix: list[dict[str, Any]] = []
        failures: list[str] = []
        # Retries experienced by failed candidates before the eventual
        # success — preserved so telemetry reports the request's true
        # recovery effort, not just the winning candidate's.
        total_retries = 0
        eligible: list[tuple[float, str, str, BaseProvider]] = []

        for name, provider in provider_candidates:
            if name == "dummy":
                continue
            skip = self._skip_reason_token(name, provider, needs_tools, needs_json)
            if skip:
                matrix.append({"provider": name, "outcome": "skipped", "reason": skip})
                logger.info("PROVIDER_SKIPPED provider=%s reason=%s", name, skip)
                continue
            score = self._score(name, provider)
            models = self._candidate_models(provider, needs_tools=needs_tools)
            for model in models:
                if (name, model) in excluded:
                    matrix.append({
                        "provider": name, "model": model or "-",
                        "outcome": "skipped",
                        "reason": "attempted_in_this_execution",
                    })
                    logger.info(
                        "PROVIDER_SKIPPED provider=%s model=%s "
                        "reason=attempted_in_this_execution",
                        name, model or "-",
                    )
                    continue
                eligible.append((score, name, model, provider))
            logger.info(
                "ROUTER_SCORE provider=%s models=%d score=%.3f",
                name, len(models), score,
            )

        # The active provider is the user's explicit choice — keep it first
        # when eligible; the rest are ordered by score (capability ×
        # reliability × availability × latency). When JSON output is
        # required, providers that DO declare the capability sort before
        # ones that do not (within each group the previous order holds).
        eligible.sort(
            key=lambda item: (
                # Capability-aware routing: when JSON output is required,
                # providers that DECLARE the capability outrank ones that
                # do not (a structured task must not be served first by a
                # provider known to lack the contract). Within each group
                # the previous order holds: active provider first, then
                # by score.
                bool(needs_json and not self._supports_json_output(item[3])),
                item[1] != first,
                -item[0],
            )
        )

        if routing is None and not auto_fallback_enabled:
            # Automatic fallback is OFF: only the selected primary model is
            # attempted, never another provider or candidate model.
            primary_model = self._effective_model(provider_candidates[0][1])
            eligible = [
                item for item in eligible
                if item[1] == first and item[2] == primary_model
            ][:1]

        shared_fallback_pairs: set[tuple[str, str]] = set()
        if routing is not None:
            # Automatic Fallback is a single task toggle. When on AND the
            # global Automatic Fallback switch is on, eligible shared Model
            # Testing AVAILABLE candidates extend the primary; legacy stored
            # fallback lists/scopes are ignored. When either toggle is off,
            # the route is primary-only.
            primary_pair = (routing["provider"], routing["model"])
            manual_fallback = bool(routing.get("fallback"))
            include_shared = manual_fallback and auto_fallback_enabled
            eligible, matrix = self._routing_eligible(
                routing, needs_tools, needs_json, matrix, excluded,
                include_shared=include_shared,
            )
            shared_candidates = [
                pair for pair in self._automatic_fallback_pairs(
                    priority_provider=routing["provider"]
                ) if pair != primary_pair
            ]
            if include_shared:
                shared_fallback_pairs = set(shared_candidates)
            logger.info(
                "TASK_MODEL_ROUTING_POOL provider=%s model=%s fallback=%s "
                "shared_enabled=%s shared_pool=%d eligible=%d skipped=%d",
                str(routing["provider"])[:64], str(routing["model"])[:120],
                str(manual_fallback).lower(),
                str(include_shared).lower(),
                len(shared_candidates) if include_shared else 0,
                len(eligible),
                sum(1 for entry in matrix if entry.get("outcome") == "skipped"),
            )
            first = routing["provider"]
            if not eligible:
                reason = self._manual_failure_reason(matrix, routing)
                skipped_reasons = sorted({
                    str(entry.get("reason"))[:80]
                    for entry in matrix
                    if entry.get("outcome") == "skipped" and entry.get("reason")
                })[:8]
                logger.warning(
                    "TASK_MODEL_ROUTING_UNAVAILABLE provider=%s model=%s reason=%s "
                    "exhaustion_reasons=%s",
                    str(routing["provider"])[:64], str(routing["model"])[:120],
                    str(reason)[:80], ",".join(skipped_reasons) or "-",
                )
                response = ProviderResponse(
                    text=(
                        "The task's configured model is unavailable; no fallback "
                        "was allowed or none was available."
                    ),
                    provider_name="",
                    success=False,
                    metadata={
                        "reason": reason,
                        "failure_reason": reason,
                        "fallback_exhausted": False,
                        "exhaustion_reasons": skipped_reasons,
                        "provider_matrix": matrix,
                    },
                )
                return self._with_routing_evidence(response, routing, matrix)

                # The configured primary for the owner-facing record. Under manual
        # routing it is the task's own choice, never the mesh's default.
        primary_provider = first
        primary_model = (
            str(routing["model"])
            if routing is not None
            else self._effective_model(provider_candidates[0][1])
        )
        total = len(eligible)
        # An ambiguous 429 may spend ONE sibling probe per provider for THIS
        # invocation. The budget is local: a new chat() starts fresh, bounded
        # by whatever health state earlier calls established.
        probe = _AmbiguityProbe()
        attempted: list[tuple[str, str]] = []
        attempted_detail: list[dict[str, Any]] = []
        # A provider whose own limit evidence proved THIS request cannot fit
        # contributes ONE attempt, not one per model. The block is local to
        # this invocation: no provider-wide penalty is recorded, so a later
        # request can still use its other models.
        size_blocked: set[str] = set()
        for idx, (score, name, model, provider) in enumerate(eligible):
            if name in size_blocked:
                matrix.append({
                    "provider": name, "model": model or "-",
                    "outcome": "skipped", "reason": "request_exceeds_provider_limit",
                })
                logger.info(
                    "PROVIDER_SKIPPED provider=%s model=%s reason=request_exceeds_provider_limit",
                    name, model or "-",
                )
                continue
            # A candidate that stopped being eligible WHILE this request ran
            # (its provider was disabled/cooled down by an earlier candidate,
            # or the pair itself was just proved dead) is not contacted. The
            # pool was built up front; eligibility is re-proved per attempt.
            if not self._health.is_available(name) or self._model_unavailable(
                name, model, needs_tools
            ):
                from backend.ai.providers.manager.health import (
                    ProviderHealthState as _HealthState,
                )
                if not self._health.is_available(name):
                    reason = f"state={self._health.state(name)}"
                elif self._model_tool_incompatible(name, model):
                    reason = f"model={model}:tool_incompatible"
                elif self._health.model_state(name, model) == _HealthState.QUARANTINED:
                    reason = "quarantined"
                else:
                    reason = f"model={model}:unavailable"
                matrix.append({
                    "provider": name, "model": model or "-",
                    "outcome": "skipped", "reason": reason, "score": round(score, 3),
                })
                logger.info(
                    "PROVIDER_SKIPPED provider=%s model=%s reason=%s",
                    name, model or "-", reason,
                )
                continue
            logger.info(
                "ROUTER_SELECTED provider=%s model=%s score=%.3f",
                name, model or "-", score,
            )
            task_trace(
                "provider_selection", provider=name, model=model or "-", score=round(score, 3),
                attempt=idx + 1, pool_size=total,
                selection_reason="active_first_then_score_model_pool",
            )
            attempted.append((name, model or ""))
            # A probe only means something when a DISTINCT sibling model of
            # the same provider is still ahead in the pool and eligible now.
            sibling_ahead = any(
                peer == name
                and bool(peer_model)
                and peer_model != (model or "")
                and self._health.is_available(peer)
                and not self._model_unavailable(peer, peer_model, needs_tools)
                for _, peer, peer_model, _ in eligible[idx + 1:]
            )
            response = await self._attempt_with_retry(
                provider, messages, kwargs, model,
                probe=probe, sibling_ahead=sibling_ahead,
            )
            # One entry per candidate ATTEMPT (not per same-model retry), in
            # the order the router actually tried them. This is the record a
            # multi-round caller feeds back into the next round.
            attempted_detail.append({
                "provider": name,
                "model": model or "-",
                "outcome": "success" if response.success else "failed",
                "category": "" if response.success else self._failure_type(response),
            })
            if response.success:
                # A semantically-empty or all-malformed "success" is not a
                # usable execution answer. When another eligible provider is
                # healthy, fail over to it for THIS request — bounded and
                # deterministic, and nothing has executed yet (no tool has
                # run), so a destructive action can never double-run. The
                # provider is NOT cooled down: an empty/stalled model output
                # is a request-level quality signal, penalized via the
                # quality metrics; a single provider keeps the dispatcher's
                # own bounded nudge-retry as its recovery path.
                no_output = self._has_no_usable_output(response)
                # Structured-output contract failure: the caller may attach
                # a validator (e.g. "the text must parse as a task-candidate
                # JSON object"). A transport-success response whose content
                # VIOLATES the requested structured contract is the provider
                # model's fault — the same failover treatment as no_output,
                # gated identically (bounded, no cooldown, only when another
                # eligible candidate remains). The validator is called with
                # a copy of the text; it must be deterministic and content-
                # free from the manager's perspective.
                validator = kwargs.get("output_validator")
                contract_violation = False
                if validator is not None and not no_output:
                    try:
                        contract_violation = not bool(validator(response))
                    except Exception:
                        # A crashing validator must never turn a valid
                        # response into a provider failure.
                        contract_violation = False
                if (no_output or contract_violation) and idx + 1 < len(eligible):
                    category = (
                        "STRUCTURED_OUTPUT" if (response.tool_calls or [])
                        else "MALFORMED_JSON" if contract_violation
                        else "EMPTY_RESPONSE"
                    )
                    if contract_violation:
                        # Same quality feedback as the empty-output path: a
                        # model that returns non-JSON for a structured request
                        # is penalized in the router score (never cooled down).
                        self._metrics.record_quality(name, False)
                    matrix.append({
                        "provider": name, "model": model or "-",
                        "outcome": category.lower(), "score": round(score, 3),
                    })
                    attempted_detail[-1]["outcome"] = category.lower()
                    logger.info(
                        "AI_PROVIDER_FAILURE provider=%s model=%s category=%s failover=1",
                        name, model or "-", category,
                    )
                    self._log_fallback_start(
                        failed_provider=name,
                        failed_model=model or "",
                        failure_category=category.lower(),
                        next_provider=eligible[idx + 1][1],
                        next_model=eligible[idx + 1][2],
                        attempt=idx + 1,
                        pool_size=total,
                    )
                    task_trace(
                        "provider_fallback", failed_provider=name,
                        failed_model=model or "-", failure_category=category.lower(),
                        next_provider=eligible[idx + 1][1],
                        next_model=eligible[idx + 1][2],
                        reason="structured_output_contract" if contract_violation else "empty_response",
                        attempt=idx + 1, pool_size=total,
                    )
                    continue
                # Last candidate: the response is returned unchanged and the
                # CALLER owns the final classification (the interpreter's
                # fail-closed parser reports the precise category and can
                # never admit unparseable content — no fabricated candidate
                # can reach task creation/persistence).
                matrix.append({
                    "provider": name, "model": model or "-",
                    "outcome": "success", "score": round(score, 3),
                })
                provider_fallback = name != first
                # A same-provider MODEL fallback is a fallback too. Detecting
                # one only by a provider-name change loses it completely, so
                # the serving model is compared with the FIRST attempted one.
                model_fallback = bool(
                    not provider_fallback
                    and attempted
                    and attempted[0][0] == name
                    and attempted[0][1] != (model or "")
                )
                if provider_fallback or model_fallback:
                    meta = dict(response.metadata or {})
                    meta["fallback"] = True
                    meta["fallback_to"] = name
                    meta["fallback_to_model"] = model or None
                    if provider_fallback:
                        meta["fallback_from"] = first or None
                        meta["fallback_from_model"] = (
                            attempted[0][1]
                            if attempted and attempted[0][0] == first
                            else None
                        )
                    else:
                        meta["fallback_from"] = name
                        meta["fallback_from_model"] = attempted[0][1] or None
                        meta["model_fallback"] = True
                    logger.info(
                        "AI_PROVIDER_FAILOVER from=%s/%s to=%s/%s model_fallback=%s",
                        meta.get("fallback_from") or "-",
                        meta.get("fallback_from_model") or "-",
                        name, model or "-", model_fallback,
                    )
                    response = replace(response, metadata=meta)
                meta = dict(response.metadata or {})
                # The model that actually served this request, when a candidate
                # list supplied one — the dispatcher reports this as the model.
                if model and not meta.get("model"):
                    meta["model"] = model
                meta["candidates_attempted"] = len(attempted)
                meta["attempted_candidates"] = list(attempted_detail)
                meta["configured_primary_provider"] = primary_provider or None
                meta["configured_primary_model"] = primary_model or None
                if total_retries:
                    meta["ai_retry_count"] = int(meta.get("ai_retry_count", 0) or 0) + total_retries
                meta["provider_matrix"] = matrix
                response = replace(response, metadata=meta)
                if routing is not None:
                    response = self._with_routing_evidence(
                        response, routing, matrix, used=(name, model or "")
                    )
                return response
            total_retries += int((response.metadata or {}).get("ai_retry_count", 0) or 0)
            failed_category = self._failure_type(response)
            self._remember_rejection_evidence(
                name, provider, model, response, failed_category, needs_tools, size_blocked,
            )
            # The matrix entry carries the normalized category so a consumer
            # (e.g. the continuation diagnostic) can act on the EXACT pair and
            # failure kind this routing decision already classified.
            matrix.append({
                "provider": name, "model": model or "-",
                "outcome": "failed", "category": failed_category,
                "reason": (response.text or "")[:200],
            })
            failures.append(
                f"{name}/{model or '-'}: success=False ({(response.text or '')[:200]})"
            )
            if idx + 1 < len(eligible):
                self._log_fallback_start(
                    failed_provider=name,
                    failed_model=model or "",
                    failure_category=failed_category,
                    next_provider=eligible[idx + 1][1],
                    next_model=eligible[idx + 1][2],
                    attempt=idx + 1,
                    pool_size=total,
                )
            task_trace(
                "provider_fallback", failed_provider=name, failed_model=model or "-",
                failure_category=self._failure_type(response),
                next_provider=(eligible[idx + 1][1] if idx + 1 < len(eligible) else "emergency_fallback"),
                next_model=(eligible[idx + 1][2] if idx + 1 < len(eligible) else "-"),
                reason=bound_text(response.text, 160), attempt=idx + 1, pool_size=total,
            )

        automatic_pool_attempted = any(
            (entry.get("provider"), entry.get("model")) in shared_fallback_pairs
            and entry.get("outcome") in (
                "failed", "empty_response", "malformed_json", "structured_output",
            )
            for entry in matrix
        )
        response = await self._fallback(
            messages,
            failures=failures,
            matrix=matrix,
            retries=total_retries,
            attempted=attempted_detail,
            configured_primary=(primary_provider, primary_model),
            routing=routing,
            automatic_fallback_attempted=automatic_pool_attempted,
            **kwargs,
        )
        if routing is not None:
            response = self._with_routing_evidence(response, routing, matrix)
        return response

    def vision(self, messages: list[dict[str, Any]], images: list[bytes], **kwargs: Any) -> ProviderResponse:
        """Send a vision request. Never raises."""
        provider = self._get_healthy_provider()
        if provider is None:
            return ProviderResponse(
                text="All AI providers failed. Last error: no healthy vision provider",
                provider_name="",
                success=False,
                metadata={"fallback": True, "emergency": True, "fallback_exhausted": True},
            )
        provider_name = provider.name
        start = time.perf_counter()
        try:
            response = provider.vision(messages, images, **kwargs)
            latency = time.perf_counter() - start
            self._metrics.record(provider_name, latency=latency, error="")
            return response
        except Exception as exc:
            latency = time.perf_counter() - start
            self._metrics.record(provider_name, latency=latency, error=str(exc))
            logger.warning("ProviderManager: '%s' crashed during vision: %s", provider_name, exc)
            return self._fallback_vision(messages, images, **kwargs)

    def stream(self, messages: list[dict[str, Any]], **kwargs: Any) -> Iterator[ProviderResponse]:
        """Stream a chat response. Yields an honest failure on error."""
        provider = self._get_healthy_provider()
        if provider is None:
            yield ProviderResponse(
                text="All AI providers failed. Last error: no healthy streaming provider",
                provider_name="",
                success=False,
                metadata={"fallback": True, "emergency": True, "fallback_exhausted": True},
            )
            return
        try:
            yield from provider.stream(messages, **kwargs)
        except Exception as exc:
            logger.warning("ProviderManager: '%s' crashed during stream: %s", provider.name, exc)
            self._metrics.record(provider.name, latency=0.0, error=str(exc))
            yield ProviderResponse(
                text=f"All AI providers failed. Last error: {exc}",
                provider_name="",
                success=False,
                metadata={"fallback": True, "emergency": True, "fallback_exhausted": True},
            )

    def count_tokens(self, text: str) -> int:
        """Estimate token count using the active provider. Never raises."""
        provider = self._get_healthy_provider()
        if provider is None:
            return max(1, len(text) // 4)
        try:
            return provider.count_tokens(text)
        except Exception:
            return max(1, len(text) // 4)

    async def web_search(self, query: str, **kwargs: Any) -> dict[str, Any]:
        """Run a web search through a registered retrieval provider.

        Never raises and NEVER routes through chat fallbacks: the first
        available ``web_search``-kind provider serves the request (single
        attempt; retries/cooldowns stay owned by the existing health
        tracker). Failures are classified into the same categories as chat
        failures so auth errors disable and rate limits cool down exactly
        like every other provider.
        """
        provider: BaseProvider | None = None
        provider_name = ""
        for name, candidate in self._ordered_candidates(include_all=True):
            if (
                self._capability_kind(candidate) == "web_search"
                and self._health.is_available(name)
            ):
                provider = candidate
                provider_name = name
                break
        if provider is None:
            return {
                "success": False,
                "query": query,
                "results": [],
                "metadata": {},
                "error": "Web search is unavailable — no provider is configured.",
            }

        started = time.perf_counter()
        try:
            result = await guarded_await(
                provider.search(query, **kwargs),
                name=f"provider:search:{provider_name}",
                timeout=_PROVIDER_RPC_TIMEOUT,
            )
        except asyncio.TimeoutError:
            latency = time.perf_counter() - started
            self._metrics.record(provider_name, latency=latency, error="timeout")
            self._health.record_failure(provider_name, "timeout", None)
            logger.warning("ProviderManager: '%s' timed out during web search", provider_name)
            return {
                "success": False,
                "query": query,
                "results": [],
                "metadata": {"failure_type": "timeout"},
                "error": "Web search request timed out.",
            }
        except Exception as exc:
            latency = time.perf_counter() - started
            self._metrics.record(
                provider_name, latency=latency, error=f"{type(exc).__name__}: {exc}",
            )
            self._health.record_failure(provider_name, "network", None)
            logger.warning("ProviderManager: '%s' crashed during web search: %s",
                           provider_name, type(exc).__name__)
            return {
                "success": False,
                "query": query,
                "results": [],
                "metadata": {"failure_type": "network"},
                "error": "Web search request failed.",
            }

        latency = time.perf_counter() - started
        meta = result.get("metadata") or {} if isinstance(result, dict) else {}
        if isinstance(result, dict) and result.get("success"):
            self._metrics.record(provider_name, latency=latency, error="")
            self._health.record_success(provider_name)
            return result

        # Classify the failure through the SAME machinery as chat so the
        # cooldown/quarantine rules apply uniformly.
        error_text = str(result.get("error") or "search failed") if isinstance(result, dict) else "search failed"
        self._metrics.record(provider_name, latency=latency, error=error_text[:200])
        self._apply_failure(provider_name, str(meta.get("failure_type") or "unknown"),
                            ProviderResponse(text=error_text[:200], provider_name=provider_name,
                                             success=False, metadata=dict(meta)))
        return result if isinstance(result, dict) else {
            "success": False, "query": query, "results": [],
            "metadata": {}, "error": error_text,
        }

    # ── Provider management ──

    def register_provider(self, provider: BaseProvider) -> bool:
        return self._registry.register(provider)

    def unregister_provider(self, name: str) -> bool:
        return self._registry.unregister(name)

    def switch_provider(self, name: str) -> bool:
        if not self._registry.has(name):
            logger.warning("ProviderManager: cannot switch to '%s' — not registered", name)
            return False
        return self._registry.switch_provider(name)

    def apply_selection(self, provider: str, model: str = "") -> bool:
        """Switch the active provider and apply the selected model to the
        runtime provider instance in one call.

        This is the single path UI selections (web + glass) and the chat
        entry points use so the (provider, model) pair the user picks is
        exactly what the runtime sends at request time. The model is
        written to the registered provider's OWN config object (the
        authoritative one) — never a divergent copy.
        """
        if not provider or not self._registry.has(provider):
            logger.warning("ProviderManager: apply_selection: provider '%s' not registered", provider)
            return False
        self._registry.switch_provider(provider)
        if model:
            config = self._config_for(provider)
            if config is not None:
                config.default_model = model
                logger.info("ProviderManager: applied model '%s' to runtime provider '%s'", model, provider)
        return True

    def get_active_name(self) -> str:
        return self._registry.active_name

    def get_active(self) -> BaseProvider:
        return self._registry.get_active()

    def list_providers(self) -> list[str]:
        return self._registry.list()

    def list_metadata(self) -> list[dict[str, Any]]:
        return self._registry.list_metadata()

    def provider_health(self, name: str) -> dict[str, Any]:
        return self._registry.health_status(name)

    def capabilities(self, name: str | None = None) -> Any:
        from backend.ai.providers.base.capabilities import ProviderCapabilities
        provider = self._registry.get(name) if name else self._get_healthy_provider()
        if provider is None:
            return ProviderCapabilities()
        return provider.capabilities

    def metrics_snapshot(self) -> dict[str, dict[str, Any]]:
        return self._metrics.snapshot()

    @property
    def registry(self) -> ProviderRegistry:
        return self._registry

    @property
    def config_manager(self) -> ProviderConfigManager:
        return self._config_mgr

    def _config_for(self, name: str) -> ProviderConfig:
        """Return the ONE authoritative ProviderConfig for a provider.

        Registered providers own the config instance used at request time
        (``provider.config``). The config manager must never hold a
        divergent copy of a registered provider's config, otherwise a
        model selected through the UI never reaches the runtime request.
        Unregistered (default-only) providers fall back to the config
        manager so discovery/status still has something to read.
        """
        provider = self._registry.get(name)
        if provider is not None:
            return provider.config
        return self._config_mgr.get_config(name)

    def get_provider_config(self, name: str | None = None) -> ProviderConfig:
        """Return the authoritative ProviderConfig (active if name is None).

        This is the SINGLE source of truth for a provider's runtime
        configuration — the same object the provider instance reads when
        it builds a request. Model/provider selection must go through this
        so the runtime always uses the selected (provider, model) pair.
        """
        if name is None:
            name = self._registry.active_name
        return self._config_for(name)

    def update_provider_config(self, name: str, field: str, value: Any) -> Any:
        """Update a provider config field. Returns the ValidationResult."""
        return self._config_mgr.update(name, field, value, config=self._config_for(name))

    def reset_provider_config(self, name: str) -> ProviderConfig:
        """Reset a provider's config to factory defaults."""
        return self._config_mgr.reset(name, config=self._config_for(name))

    def validate_provider(self, name: str) -> Any:
        """Validate a provider's config. Returns ValidationResult."""
        return self._config_mgr.validate(name, config=self._config_for(name))

    def export_configs(self) -> dict[str, dict[str, Any]]:
        """Export all provider configs as dicts."""
        return {
            name: self._config_for(name).as_dict()
            for name in sorted(set(list(self._config_mgr.list_provider_names()) + self._registry.list()))
        }

    # ── Internal ──

    def _get_healthy_provider(self) -> BaseProvider | None:
        """Return the first healthy, available REAL provider, else None.

        Dummy is never returned — production routing has no Dummy fallback.
        """
        for name, provider in self._ordered_candidates():
            if name == "dummy":
                continue
            if self._health.is_available(name) and self._provider_healthy(provider):
                return provider
        logger.warning("ProviderManager: no healthy real provider available")
        return None

    # ── Routing helpers ──

    def _ordered_candidates(self, include_all: bool = False) -> list[tuple[str, BaseProvider]]:
        """Return ordered ``(name, provider)`` pairs: active first, then chain.

        The active provider is always included (obtained via
        ``registry.get_active()``, which is also the interface a mock registry
        exposes). Dummy is NEVER part of the production candidate set —
        production routing has no Dummy fallback under any circumstance.

        When ``include_all`` is True, every other registered non-dummy
        provider is appended as an additional safety net so a mesh with a
        healthy-but-unconfigured-fallback provider can still route to it.
        """
        candidates: list[tuple[str, BaseProvider]] = []
        active = self._registry.get_active()
        active_name = self._safe_provider_name(active)
        if active_name != "dummy":
            candidates.append((active_name, active))

        for name in self._fallback_chain:
            if not name or name == "dummy" or any(c[0] == name for c in candidates):
                continue
            provider = self._registry.get(name)
            if provider is not None:
                candidates.append((name, provider))

        if include_all:
            for name in self._registry.list():
                if name == "dummy" or any(c[0] == name for c in candidates):
                    continue
                provider = self._registry.get(name)
                if provider is not None:
                    candidates.append((name, provider))
        return candidates

    @staticmethod
    def _normalize_exclusions(value: Any) -> set[tuple[str, str]]:
        """Normalize a caller's attempt log into exact (provider, model) pairs.

        Accepts ``(provider, model)`` pairs or attempt dicts. Malformed or
        model-less entries are ignored: an exclusion can only name a pair the
        router itself could select, so it can never hide an unrelated model.
        """
        excluded: set[tuple[str, str]] = set()
        if not value:
            return excluded
        try:
            items = list(value)
        except TypeError:
            return excluded
        for item in items:
            if isinstance(item, dict):
                provider = item.get("provider")
                model = item.get("model")
            else:
                try:
                    provider, model = item
                except (TypeError, ValueError):
                    continue
            provider = str(provider or "").strip()
            model = str(model or "").strip()
            if provider and model and model != "-":
                excluded.add((provider, model))
        return excluded

    @staticmethod
    def _safe_provider_name(provider: BaseProvider) -> str:
        """Return a provider's name as a real string (empty when undetermined)."""
        name = getattr(provider, "name", "")
        if isinstance(name, str):
            return name
        try:
            pn = provider.provider_name()
            if isinstance(pn, str):
                return pn
        except Exception:
            pass
        return ""

    @staticmethod
    def _provider_healthy(provider: BaseProvider) -> bool:
        try:
            return bool(provider.health().get("healthy", False))
        except Exception:
            return False

    def _capability_kind(self, provider: BaseProvider) -> str:
        """Return a provider's capability kind ('chat' unless declared).

        Read from the CLASS so test doubles without the attribute resolve
        to 'chat' instead of an auto-mocked object.
        """
        try:
            return getattr(type(provider), "CAPABILITY_KIND", "chat") or "chat"
        except Exception:
            return "chat"

    def _skip_reason(
        self, name: str, provider: BaseProvider, needs_tools: bool, needs_json: bool = False,
    ) -> str:
        """Return a skip reason when a provider is not eligible, else "".

        ``needs_json`` is soft-capability routing: providers that do not
        declare ``supports_json`` are demoted (tried only after capable
        ones), never hard-skipped — a JSON-mode field omitted from the
        request still yields ordinary prose output that the caller's own
        validation accepts or rejects downstream.
        """
        if self._capability_kind(provider) != "chat":
            # Retrieval capabilities (e.g. web search) are never candidates
            # for chat routing regardless of health or selection state.
            return f"capability={self._capability_kind(provider)}"
        if not self._health.is_available(name):
            return f"state={self._health.state(name)}"
        if not self._provider_healthy(provider):
            return "unhealthy"
        if needs_tools and not self._supports_tools(provider):
            return "capability=no_tool_calls"
        return ""

    def _skip_reason_token(
        self, name: str, provider: BaseProvider, needs_tools: bool, needs_json: bool = False,
    ) -> str:
        """A bounded, distinct skip reason token for diagnostics and logs."""
        skip = self._skip_reason(name, provider, needs_tools, needs_json)
        if not skip:
            return ""
        if skip.startswith("state="):
            return skip.split("=", 1)[1]
        if skip == "unhealthy":
            try:
                health = provider.health()
                detail = (
                    str(health.get("reason") or "").lower()
                    if isinstance(health, dict) else ""
                )
            except Exception:
                detail = ""
            if "disabled" in detail:
                return "disabled"
            if any(
                marker in detail
                for marker in (
                    "api key", "credential", "not configured",
                    "missing key", "no key",
                )
            ):
                return "credentials_missing"
            return "unhealthy"
        return skip

    @staticmethod
    def _supports_json_output(provider: BaseProvider) -> bool:
        """True when the provider declares structured/JSON output support."""
        try:
            return bool(provider.capabilities.supports_json)
        except Exception:
            return False

    @staticmethod
    def _supports_tools(provider: BaseProvider) -> bool:
        """True when the provider declares native tool/function calling."""
        try:
            caps = provider.capabilities
            return bool(caps.supports_tools or caps.supports_function_call)
        except Exception:
            return False

    def _score(self, name: str, provider: BaseProvider) -> float:
        """Deterministic provider score: reliability × latency × streak.

        The formula is deliberately simple and explainable in logs:
          base 1.0
          × (0.5 + 0.5 × HTTP success rate)   when the provider has history
          × latency factor (≤1, lower latency scores higher)
          − 0.1 per consecutive failure (max 0.5)
          + 0.05 per consecutive success (max 0.2)
        """
        score = 1.0
        metrics = self._metrics.get(name)
        if metrics.requests:
            score *= 0.5 + 0.5 * metrics.success_rate
            avg = metrics.average_latency
            if avg > 0:
                score *= min(1.0, 2.0 / max(0.5, avg))
            if metrics.quality_requests:
                score *= 0.5 + 0.5 * metrics.quality_success_rate
        score -= min(0.5, 0.1 * self._health.consecutive_failures(name))
        score += min(0.2, 0.05 * self._health.consecutive_successes(name))
        return round(max(0.0, score), 4)

    def _effective_model(self, provider: BaseProvider) -> str:
        """Return the model this provider instance will actually request.

        The configured value IS the model (the owner's selection, applied by
        ``apply_selection``) — returned verbatim, with no substitution, so the
        router's candidate list, its unavailable-model marking and the request
        all name the same id.
        """
        try:
            return (provider.config.default_model or "").strip()
        except Exception:
            return ""

    def _remember_rejection_evidence(
        self,
        name: str,
        provider: BaseProvider,
        model: str,
        response: ProviderResponse,
        failed_category: str,
        needs_tools: bool,
        size_blocked: set[str],
    ) -> None:
        """Store what a failure PROVED, so the same request is not repeated.

        Three distinct pieces of evidence, each at its own scope:

        * a model rejected tool/function calling → that pair leaves
          tool-requiring pools for a bounded TTL (plain chat keeps it);
        * the request is larger than the provider's own token-per-minute
          limit → the pair is unavailable and NO sibling model of that
          provider is sent the identical oversized request in this call;
        * HTTP 413 (request larger than the model's context window) → the pair
          is unavailable, but siblings are still tried: another model may have
          a larger window, and that is a request-size question, not a budget.
        """
        meta = response.metadata or {}
        target = model or self._effective_model(provider)
        if not target:
            return
        if (
            needs_tools
            and failed_category in ("request", "model_not_found")
            and is_tool_capability_rejection(meta, response.text or "")
        ):
            self._mark_tool_incompatible(name, target)
            return
        if request_exceeds_rate_limit(meta, response.text or ""):
            self._mark_model_unavailable(name, target)
            size_blocked.add(name)
            logger.warning(
                "PROVIDER_REQUEST_EXCEEDS_LIMIT provider=%s model=%s action=skip_sibling_models",
                name, target,
            )
            return
        if str(meta.get("http_status") or "") == str(_REQUEST_TOO_LARGE_STATUS):
            self._mark_model_unavailable(name, target)
            logger.warning(
                "PROVIDER_REQUEST_TOO_LARGE provider=%s model=%s action=mark_pair",
                name, target,
            )

    def _model_unavailable(self, name: str, model: str, needs_tools: bool = False) -> bool:
        """True when the (name, model) pair is out of the pool right now.

        A permanent configuration error (``model_not_found``), a transient
        model-level cooldown and a proved tool-calling rejection share this ONE
        check, so none is ever turned into a provider-wide skip. The tool
        rejection counts only for a request that needs tools.
        """
        if not model:
            return False
        if needs_tools and self._model_tool_incompatible(name, model):
            return True
        until = self._unavailable_models.get((name, model))
        if until is not None and time.monotonic() < until:
            return True
        return not self._health.is_model_available(name, model)

    def _mark_tool_incompatible(self, name: str, model: str) -> None:
        """Remember that ONE model rejected this request FORMAT (tool calling).

        Provider capability flags are provider-wide, so a model in a discovered
        candidate pool can still refuse tools. Without this memory the router
        re-sends the whole tool-bearing request to the same model on every
        request. Bounded by TTL and entry count; the provider keeps its state.
        """
        if not model:
            return
        now = time.monotonic()
        self._tool_incompatible_models = {
            pair: until for pair, until in self._tool_incompatible_models.items()
            if until > now
        }
        if len(self._tool_incompatible_models) >= _TOOL_INCOMPATIBLE_MAX:
            oldest = min(self._tool_incompatible_models, key=self._tool_incompatible_models.get)
            self._tool_incompatible_models.pop(oldest, None)
        self._tool_incompatible_models[(name, model)] = now + _TOOL_INCOMPATIBLE_TTL
        logger.warning("PROVIDER_MODEL_TOOL_INCOMPATIBLE provider=%s model=%s", name, model)

    def _model_tool_incompatible(self, name: str, model: str) -> bool:
        """True while a (provider, model) pair is proved unable to take tools."""
        if not model:
            return False
        until = self._tool_incompatible_models.get((name, model))
        if until is None:
            return False
        if time.monotonic() >= until:
            self._tool_incompatible_models.pop((name, model), None)
            return False
        return True

    def _mark_model_cooling(
        self, name: str, model: str, seconds: float | None, category: str,
    ) -> None:
        """Cool down ONE (provider, model) pair, never the provider."""
        self._health.record_model_failure(name, model, category, seconds)

    @staticmethod
    def _log_fallback_start(
        *,
        failed_provider: str,
        failed_model: str,
        failure_category: str,
        next_provider: str,
        next_model: str,
        attempt: int,
        pool_size: int,
    ) -> None:
        """Log a fallback transition BEFORE the replacement is attempted.

        A model fallback (same provider, different model) and a provider
        fallback (different provider) share this ONE event so the two are
        always distinguishable by ``kind``. A same-model retry never emits it:
        it happens inside ONE candidate attempt.
        """
        logger.info(
            "AI_FALLBACK_START kind=%s from=%s/%s to=%s/%s reason=%s attempt=%d pool=%d",
            "model" if next_provider == failed_provider else "provider",
            failed_provider, failed_model or "-",
            next_provider, next_model or "-",
            failure_category or "unknown", attempt, pool_size,
        )

    def _escalate_if_provider_wide(
        self, name: str, model: str, ftype: str, retry_after: float | None = None,
    ) -> None:
        """Open the provider circuit when DIFFERENT models keep failing.

        One model timing out is that model's problem; three distinct models
        of the same provider failing inside the window is the provider
        (or its account) failing, so the EXISTING circuit breaker takes
        over — cooldown now, quarantine on a run of failures.
        """
        now = time.monotonic()
        recent = {
            mid: ts for mid, ts in self._provider_model_failures.get(name, {}).items()
            if now - ts <= _PROVIDER_OUTAGE_WINDOW
        }
        recent[model] = now
        self._provider_model_failures[name] = recent
        if len(recent) < _PROVIDER_OUTAGE_MODELS:
            return
        logger.warning(
            "PROVIDER_OUTAGE provider=%s distinct_models=%d category=%s",
            name, len(recent), ftype,
        )
        self._provider_model_failures.pop(name, None)
        self._health.record_failure(name, ftype, retry_after)

    def _mark_model_unavailable(self, name: str, model: str) -> None:
        """Mark a (provider, model) pair unavailable so it is not retried.

        A 404 model-not-found is a permanent configuration error for THAT
        model. It must never be hammered on every request; the TTL allows a
        re-check later (e.g. after the provider re-enables the model) without
        requiring a process restart.
        """
        self._unavailable_models[(name, model)] = time.monotonic() + _MODEL_UNAVAILABLE_TTL
        logger.warning("PROVIDER_MODEL_UNAVAILABLE provider=%s model=%s", name, model)

    def _candidate_models(
        self, provider: BaseProvider, needs_tools: bool = False,
    ) -> list[str]:
        """Return the COMPLETE ordered model-level candidate list for a provider.

        First the provider's configured model (the user's selection, never
        demoted), then EVERY discovery-fed candidate model in free-first
        order (duplicates and the configured model removed). There is
        deliberately NO per-provider cap: candidate-pool completeness is the
        router's input. Bounded EXECUTION is a separate, explicit policy
        (one attempt per candidate, one immediate retry for transient
        failures, request-level RPC timeout) — never a hidden truncation of
        the pool before the fallback policy runs.
        """
        name = self._safe_provider_name(provider)
        configured = ""
        try:
            configured = (provider.config.default_model or "").strip()
        except Exception:
            configured = ""
        pool: list[str] = []
        if configured:
            pool.append(configured)
        seen = {configured}
        for mid in self._model_candidates.get(name, []):
            mid = (mid or "").strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            pool.append(mid)
        # The configured model was proven unusable (404/model_not_found) in this
        # process and no discovery feed supplied a replacement: the provider's
        # curated offline catalog keeps it eligible instead of dropping the
        # provider. Consulted ONLY after that proof, so the user's selected
        # model is never silently bypassed, and no id is invented here.
        if configured and self._model_unavailable(name, configured):
            for mid in self._catalog_models(name):
                mid = (mid or "").strip()
                if not mid or mid in seen:
                    continue
                seen.add(mid)
                pool.append(mid)
        # A pair the router already proved dead (or is cooling down) leaves the
        # pool here — never by disabling the provider, whose other models stay
        # eligible. Nothing left to try means the provider contributes nothing.
        available = [
            mid for mid in pool if not self._model_unavailable(name, mid, needs_tools)
        ]
        if available:
            return available
        return (
            []
            if (configured and self._model_unavailable(name, configured, needs_tools))
            else [""]
        )

    @staticmethod
    def _catalog_models(name: str) -> list[str]:
        """Curated offline model ids for one provider (never invented)."""
        try:
            from backend.ai.model_discovery import fallback_catalog

            return list(fallback_catalog().get(name, []))
        except Exception:  # noqa: BLE001 — a missing catalog never breaks routing
            return []

    # ── Per-task routing preferences (no second router) ──

    @staticmethod
    def _task_routing(value: Any) -> tuple[dict[str, Any] | None, str]:
        """Validate a request's routing preference: ``(routing, error)``.

        An ABSENT preference is the existing routing (``None``, no error). A
        malformed one is an honest failure — never a silent fall back to the
        owner-wide default the owner explicitly overrode.
        """
        if not value:
            return None, ""
        from backend.ai.task_model_routing import (
            TaskModelRoutingError,
            normalize_routing,
        )

        try:
            # STRUCTURE only: a stored manual route must stay usable while the
            # model catalog is transient, stale or curated. The configured
            # pair is attempted and the provider's own answer is the evidence.
            normalized = normalize_routing(value, require_catalog=False)
        except TaskModelRoutingError as exc:
            return None, f"The task's model selection is invalid: {exc}"
        return (normalized or None), ""

    def _automatic_fallback_pairs(self, priority_provider: str = "") -> list[tuple[str, str]]:
        """Every (provider, model) proven AVAILABLE by Model Testing.

        The source is the existing candidate pool fed by Test Modules and
        restored from its durable document; untested or failed models are
        never present. The request's primary provider is ordered first so
        same-provider fallback is tried before cross-provider fallback.
        """
        provider_order: list[str] = []
        if priority_provider:
            provider_order.append(priority_provider)
        for name, _provider in self._ordered_candidates(include_all=True):
            if name and name not in provider_order:
                provider_order.append(name)
        for name in self._model_candidates:
            if name not in provider_order:
                provider_order.append(name)
        pairs: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for provider_name in provider_order:
            if not provider_name or provider_name == "dummy":
                continue
            for raw_model in self._model_candidates.get(provider_name, []):
                model = str(raw_model or "").strip()
                if not model:
                    continue
                pair = (provider_name, model)
                if pair in seen:
                    continue
                seen.add(pair)
                pairs.append(pair)
        return pairs

    def _routing_eligible(
        self,
        routing: dict[str, Any],
        needs_tools: bool,
        needs_json: bool,
        matrix: list[dict[str, Any]],
        excluded: set[tuple[str, str]] | None = None,
        *,
        auto_fallback: bool = True,
        include_shared: bool | None = None,
    ) -> tuple[list[tuple[float, str, str, BaseProvider]], list[dict[str, Any]]]:
        """The primary attempt plus eligible shared Model Testing candidates.

        The primary pair is always first. When the task's Automatic Fallback
        toggle and the global Automatic Fallback switch are both on, deduped
        AVAILABLE Model Testing pairs are appended in a bounded number (never
        the primary, never legacy configured lists). Capabilities,
        credentials/provider enablement, health, model cooldown/quarantine,
        tool compatibility and execution-scoped exclusions are checked per
        pair before any call.
        """
        from backend.ai.providers.manager.health import ProviderHealthState
        from backend.ai.task_model_routing import routing_pairs

        if include_shared is None:
            include_shared = auto_fallback
        include_shared = bool(
            include_shared
            and routing.get("fallback")
            and self._fallback_settings.get("enabled", True)
        )
        configured = list(routing_pairs(routing))
        shared_candidates: list[tuple[str, str]] = []
        if include_shared:
            primary_pair = (routing["provider"], routing["model"])
            for pair in self._automatic_fallback_pairs(
                priority_provider=routing["provider"]
            ):
                if pair == primary_pair or pair in configured or pair in shared_candidates:
                    continue
                shared_candidates.append(pair)

        eligible: list[tuple[float, str, str, BaseProvider]] = []

        def _candidate_reason(
            provider_name: str, model: str,
        ) -> tuple[str, BaseProvider | None]:
            if excluded and (provider_name, model) in excluded:
                return "attempted_in_this_execution", None
            provider = self._registry.get(provider_name)
            if provider is None:
                return "not_registered", None
            if not bool(getattr(provider, "is_enabled", True)):
                return "disabled", provider
            if self._model_unavailable(provider_name, model, needs_tools):
                model_state = self._health.model_state(provider_name, model)
                if self._model_tool_incompatible(provider_name, model):
                    return f"model={model}:tool_incompatible", provider
                if model_state == ProviderHealthState.QUARANTINED:
                    return "quarantined", provider
                if model_state == ProviderHealthState.COOLING_DOWN:
                    return "cooling_down", provider
                return f"model={model}:unavailable", provider
            skip = self._skip_reason_token(
                provider_name, provider, needs_tools, needs_json,
            )
            return skip, provider

        def _record_candidate(
            provider_name: str, model: str, source: str, reason: str,
        ) -> None:
            if reason:
                matrix.append({
                    "provider": provider_name, "model": model,
                    "outcome": "skipped", "reason": reason,
                })
                logger.info(
                    "TASK_MODEL_ROUTING_CANDIDATE provider=%s model=%s "
                    "source=%s decision=skipped reason=%s",
                    str(provider_name)[:64], str(model)[:120], source,
                    str(reason)[:80],
                )
                logger.info(
                    "PROVIDER_SKIPPED provider=%s model=%s reason=%s",
                    str(provider_name)[:64], str(model)[:120], str(reason)[:80],
                )
            else:
                logger.info(
                    "TASK_MODEL_ROUTING_CANDIDATE provider=%s model=%s "
                    "source=%s decision=eligible",
                    str(provider_name)[:64], str(model)[:120], source,
                )

        for provider_name, model in configured:
            reason, provider = _candidate_reason(provider_name, model)
            _record_candidate(provider_name, model, "configured", reason)
            if reason or provider is None:
                continue
            eligible.append((0.0, provider_name, model, provider))

        added_shared = 0
        for provider_name, model in shared_candidates:
            if added_shared >= _MAX_SHARED_ROUTING_CANDIDATES:
                logger.info(
                    "TASK_MODEL_ROUTING_POOL truncated=1 limit=%d provider=%s model=%s",
                    _MAX_SHARED_ROUTING_CANDIDATES,
                    str(routing["provider"])[:64], str(routing["model"])[:120],
                )
                break
            reason, provider = _candidate_reason(provider_name, model)
            _record_candidate(provider_name, model, "shared", reason)
            if reason or provider is None:
                continue
            eligible.append((0.0, provider_name, model, provider))
            added_shared += 1
        return eligible, matrix

    @staticmethod
    def _manual_failure_reason(matrix: list[dict[str, Any]], routing: dict[str, Any]) -> str:
        """The precise reason NO persisted primary candidate is runnable.

        Only the persisted primary counts here. Actual request failures are
        reported by the exhaustion path; here every candidate was skipped
        before any request, so the most specific skip wins.
        """
        from backend.ai.task_model_routing import (
            ROUTING_REASON_ATTEMPTED,
            ROUTING_REASON_COOLING_DOWN,
            ROUTING_REASON_NO_CANDIDATE,
            ROUTING_REASON_NOT_REGISTERED,
            routing_pairs,
        )

        configured = set(routing_pairs(routing))
        reasons = {
            entry.get("reason")
            for entry in matrix
            if (entry.get("provider"), entry.get("model")) in configured
            and entry.get("outcome") == "skipped"
        }
        for reason in (
            ROUTING_REASON_ATTEMPTED,
            ROUTING_REASON_COOLING_DOWN,
            ROUTING_REASON_NOT_REGISTERED,
            "disabled",
            "unhealthy",
            "credentials_missing",
            "quarantined",
        ):
            if reason in reasons:
                return reason
        return ROUTING_REASON_NO_CANDIDATE

    def _with_routing_evidence(
        self,
        response: ProviderResponse,
        routing: dict[str, Any],
        matrix: list[dict[str, Any]],
        used: tuple[str, str] | None = None,
    ) -> ProviderResponse:
        """Attach the bounded routing decision to the response metadata.

        Only provider/model ids, outcomes and failure CATEGORIES appear — no
        prompt, no content, no credential. This is the record execution
        persists so the owner can see the configured choice, the model that
        actually answered, whether a fallback happened and why.
        """
        meta = dict(response.metadata or {})
        attempts: list[dict[str, Any]] = []
        for entry in matrix:
            if "model" not in entry:
                continue
            item: dict[str, Any] = {
                "provider": entry.get("provider", ""),
                "model": entry.get("model", ""),
                "outcome": entry.get("outcome", ""),
            }
            if entry.get("category"):
                item["category"] = str(entry["category"])[:64]
            if entry.get("reason"):
                item["reason"] = str(entry["reason"])[:120]
            attempts.append(item)
        used_provider, used_model = used if used else ("", "")
        configured = (routing["provider"], routing["model"])
        fallback_occurred = bool(used_provider) and (used_provider, used_model) != configured
        fallback_reason = ""
        if fallback_occurred:
            for item in attempts:
                if item["outcome"] in ("failed", "skipped", "empty_response", "malformed_json"):
                    fallback_reason = (
                        item.get("category") or item.get("reason") or item["outcome"]
                    )
                    break
        meta["routing"] = {
            "mode": "manual",
            "configured_provider": routing["provider"],
            "configured_model": routing["model"],
            "fallback_enabled": bool(routing.get("fallback")),
            "automatic_fallback_enabled": bool(
                self._fallback_settings.get("enabled", True)
            ),
            "actual_provider": used_provider,
            "actual_model": used_model,
            "fallback_occurred": fallback_occurred,
            "fallback_reason": fallback_reason,
            "attempts": attempts,
        }
        return replace(response, metadata=meta)

    def get_model_candidates(self, provider_name: str) -> list[str]:
        """Current proven Model Testing candidates for one provider (copy)."""
        return list(self._model_candidates.get(provider_name, []))

    def provider_health_state(self, provider: str) -> dict[str, Any]:
        """Compact health/cooldown view used by maintenance gating."""
        health = self._health
        state = health.state(provider)
        return {
            "state": state,
            "available": state == ProviderHealthState.HEALTHY,
            "reason": health.last_failure_category(provider),
            "cooldown_remaining_s": round(health.cooldown_remaining(provider), 1),
            "quarantine_remaining_s": round(health.quarantine_remaining(provider), 1),
        }

    def model_health_state(self, provider: str, model: str) -> dict[str, Any]:
        """Compact per-model cooldown/quarantine view for Maintenance."""
        health = self._health
        state = health.model_state(provider, model)
        return {
            "state": state,
            "available": state == ProviderHealthState.HEALTHY,
            "cooldown_remaining_s": round(
                health.model_cooldown_remaining(provider, model), 1
            ),
            "quarantine_remaining_s": round(
                health.model_quarantine_remaining(provider, model), 1
            ),
        }

    def active_model_waits(self) -> dict[tuple[str, str], dict[str, Any]]:
        """Active model cooldowns/quarantines for Maintenance selection."""
        return self._health.model_snapshot()

    def take_expired_waits(self) -> tuple[set[str], set[tuple[str, str]]]:
        """Return and clear provider/model waits that just expired.

        Maintenance uses this when a recovery deadline is due so a quarantine
        created only by runtime routing still triggers its targeted recovery.
        """
        return (
            self._health.take_expired_provider_waits(),
            self._health.take_expired_model_waits(),
        )

    def record_maintenance_success(self, provider: str, model: str) -> bool:
        """A Model Maintenance test PROVED this pair usable.

        A user-disabled provider config is never touched; only health state
        from runtime failures is cleared by a real successful test. The model
        pool entry itself is published by the existing candidate feed.
        """
        if not provider:
            return False
        registered = self._registry.get(provider)
        if registered is not None and not bool(getattr(registered, "is_enabled", True)):
            return False
        self._health.record_success(provider)
        if model:
            self._health.record_model_success(provider, model)
        self._provider_model_failures.pop(provider, None)
        if model:
            self._unavailable_models.pop((provider, model), None)
        return True

    def enforce_provider_backoff(
        self, provider: str, seconds: float, category: str = "rate_limited",
    ) -> None:
        """Apply a persisted minimum provider wait (e.g. after a restart)."""
        name = (provider or "").strip()
        if not name:
            return
        self._health.enforce_provider_wait(name, seconds, category)

    def record_maintenance_failure(
        self,
        provider: str,
        model: str,
        status: str,
        retry_after: float | None = None,
        *,
        scope: str | None = None,
        minimum_wait_seconds: float | None = None,
    ) -> str:
        """Apply one maintenance TEST failure at its evidence-supported scope.

        Temporary limits cool down (honoring Retry-After), exhausted quota
        cools the provider, auth disables it until configuration changes, and
        a removed model is marked unavailable for that pair only. For a
        RATE_LIMITED result, ``scope='provider'`` applies the provider failure
        streak/cooldown; the default keeps the existing model-scoped behavior.
        Returns the normalized class for the maintenance state.
        """
        name = (provider or "").strip()
        model = (model or "").strip()
        kind = (status or "").strip().upper()
        if not name:
            return "unknown"
        try:
            wait = max(0.0, float(retry_after)) if retry_after is not None else 0.0
        except (TypeError, ValueError):
            wait = 0.0
        if kind == "AUTH_ERROR":
            self._health.mark_disabled(name)
            return "auth"
        if kind == "INSUFFICIENT_CREDITS":
            self._health.mark_cooling_down(name, wait or 600.0, "billing")
            return "quota"
        if kind == "RATE_LIMITED":
            seconds = wait or DEFAULT_COOLDOWN_SECONDS
            provider_wide = str(scope or "").strip().lower() in ("provider", "unknown")
            if model and not provider_wide:
                self._health.record_model_failure(name, model, "rate_limited", wait or DEFAULT_COOLDOWN_SECONDS)
            else:
                # A provider-wide 429 uses the same failure streak/circuit as
                # runtime failures so repeated Retry-After windows escalate to
                # the configured quarantine instead of cooling forever.
                self._health.record_failure(name, "rate_limited", seconds)
                if minimum_wait_seconds is not None:
                    self._health.enforce_provider_wait(
                        name, minimum_wait_seconds, "rate_limited"
                    )
            return "rate_limited"
        if kind == "INVALID_MODEL":
            if model:
                self._mark_model_unavailable(name, model)
            return "removed_model"
        category = {
            "TIMEOUT": "timeout",
            "BLOCKED": "request",
            "NOT_CONFIGURED": "request",
        }.get(kind, "unknown" if kind not in ("PROVIDER_ERROR", "UNKNOWN_ERROR") else "server" if kind == "PROVIDER_ERROR" else "unknown")
        seconds = wait or FAILURE_PENALTIES.get(category, DEFAULT_COOLDOWN_SECONDS)
        if model:
            self._health.record_model_failure(name, model, category, seconds)
        else:
            self._health.record_failure(name, category, seconds)
        return "temporary"

    def replace_tested_models(self, feed: dict[str, list[str]]) -> None:
        """Replace the completed Model Testing AVAILABLE evidence snapshot.

        Includes the configured model of a provider when Model Testing proved it
        AVAILABLE. Routing still uses ``_model_candidates`` exactly as before;
        this is only the authoritative eligibility evidence for bounded
        large-context scheduling.
        """
        clean: dict[str, list[str]] = {}
        if isinstance(feed, dict):
            for provider_name, models in feed.items():
                name = str(provider_name or "").strip()
                if not name or name == "dummy" or not isinstance(models, list):
                    continue
                ids: list[str] = []
                for raw in models:
                    mid = str(raw or "").strip()
                    if mid and mid not in ids:
                        ids.append(mid)
                if ids:
                    clean[name] = ids
        self._tested_available = clean

    def provider_concurrency_limit(self, provider_name: str) -> int:
        """Existing per-provider concurrency ceiling for one provider."""
        name = str(provider_name or "").strip()
        if not name:
            return 1
        try:
            return max(1, int(self._health.concurrency_limit(name)))
        except Exception:  # noqa: BLE001 — missing state is a conservative bound
            return 1

    def context_model_wait_seconds(
        self, provider_name: str, model: str,
    ) -> float | None:
        """Seconds until one pair can run again; ``None`` when unrecoverable.

        Read-only: consults existing provider/model health, cooldown,
        quarantine, unavailable TTL and provider enablement/credentials. Used by
        bounded large-context scheduling to wait only when recovery fits the
        request deadline, never to busy-wait or retry a permanent failure.
        """
        from backend.ai.providers.manager.health import ProviderHealthState

        name = str(provider_name or "").strip()
        model = str(model or "").strip()
        if not name or not model or name == "dummy":
            return None
        provider = self._registry.get(name)
        if provider is None:
            return None
        try:
            if not bool(getattr(provider, "is_enabled", True)):
                return None
        except Exception:  # noqa: BLE001
            return None
        if self._capability_kind(provider) != "chat":
            return None
        health = self._health
        state = health.state(name)
        if state == ProviderHealthState.DISABLED:
            return None
        provider_wait = 0.0
        if state == ProviderHealthState.QUARANTINED:
            provider_wait = health.quarantine_remaining(name)
        elif state == ProviderHealthState.COOLING_DOWN:
            provider_wait = health.cooldown_remaining(name)
        elif not self._provider_healthy(provider):
            return None
        model_wait = 0.0
        until = self._unavailable_models.get((name, model))
        if until is not None:
            left = until - time.monotonic()
            if left > 0:
                model_wait = max(model_wait, left)
        model_state = health.model_state(name, model)
        if model_state == ProviderHealthState.QUARANTINED:
            model_wait = max(model_wait, health.model_quarantine_remaining(name, model))
        elif model_state == ProviderHealthState.COOLING_DOWN:
            model_wait = max(model_wait, health.model_cooldown_remaining(name, model))
        return max(provider_wait, model_wait)

    def set_model_candidates(self, provider_name: str, models: list[str]) -> None:
        """Feed discovery-derived candidate models for one provider.

        Called by the Test Modules discovery pass. Empty input clears the
        entry. The list is trusted as-is — it must already be chat-capable,
        free-first ordered (``order_models_for_selector``), and bounded by
        the caller.
        """
        if models:
            self._model_candidates[provider_name] = [str(m) for m in models if m]
        else:
            self._model_candidates.pop(provider_name, None)

    def apply_fallback_settings(self, settings: dict[str, Any]) -> None:
        """Apply the owner's automatic-fallback policy at runtime."""
        try:
            from backend.ai.fallback_settings import normalize
            normalized = normalize(settings)
        except Exception:
            normalized = {
                "enabled": True,
                "failure_threshold": 5,
                "quarantine_seconds": 600,
            }
        self._fallback_settings = normalized
        self._health.configure_policy(
            failure_threshold=normalized["failure_threshold"],
            quarantine_seconds=float(normalized["quarantine_seconds"]),
        )
        logger.info(
            "AI_FALLBACK_POLICY enabled=%s threshold=%s quarantine_s=%s",
            normalized["enabled"], normalized["failure_threshold"],
            normalized["quarantine_seconds"],
        )

    def fallback_settings_snapshot(self) -> dict[str, Any]:
        return dict(self._fallback_settings)

    def context_model_eligible(
        self,
        provider_name: str,
        model: str,
        *,
        needs_tools: bool = False,
        needs_json: bool = False,
    ) -> bool:
        """True when one (provider, model) pair is usable RIGHT NOW.

        Reuses the manager's existing routing eligibility rules: registered,
        enabled, healthy, model not cooling/quarantined/unavailable and the
        requested capabilities present. No request is sent and no state
        changes, so a caller can honor cooldowns before assigning work.
        """
        provider_name = str(provider_name or "").strip()
        model = str(model or "").strip()
        if not provider_name or not model or provider_name == "dummy":
            return False
        provider = self._registry.get(provider_name)
        if provider is None:
            return False
        try:
            if not bool(getattr(provider, "is_enabled", True)):
                return False
        except Exception:  # noqa: BLE001 — an unreadable flag is not eligibility
            return False
        if self._skip_reason_token(provider_name, provider, needs_tools, needs_json):
            return False
        return not self._model_unavailable(provider_name, model, needs_tools)

    def context_model_pool(
        self,
        *,
        max_models: int = 4,
        needs_tools: bool = False,
        needs_json: bool = False,
    ) -> dict[str, Any]:
        """Snapshot of eligible models for bounded large-context work.

        The authoritative eligibility source is the Model Testing AVAILABLE
        evidence: the complete tested snapshot when present, plus the routing
        candidate pool for callers/tests that feed candidates directly. The
        active primary is included only when it is in that tested evidence.
        Alternatives are never untested defaults or legacy fallback lists.
        Every entry is re-checked with the manager's existing eligibility rules.
        When the global Automatic Fallback switch is off, only the primary may
        be returned (fallback-disabled behavior is never silently overridden).
        No provider call is made and no routing policy changes.
        """
        from backend.ai.model_discovery import get_model_context_length

        try:
            limit = max(1, min(int(max_models or 1), 8))
        except (TypeError, ValueError):
            limit = 4

        def _context_limit(provider_name: str, model: str) -> int:
            try:
                return max(0, int(get_model_context_length(provider_name, model) or 0))
            except Exception:  # noqa: BLE001 — missing metadata is a valid state
                return 0

        provider_candidates = [
            (name, provider)
            for name, provider in self._ordered_candidates(include_all=True)
            if name and name != "dummy"
        ]
        primary: dict[str, Any] | None = None
        primary_pair: tuple[str, str] = ("", "")
        if provider_candidates:
            primary_name, primary_provider = provider_candidates[0]
            primary_model = self._effective_model(primary_provider)
            if primary_name and primary_model:
                primary_pair = (primary_name, primary_model)
                primary = {
                    "provider": primary_name,
                    "model": primary_model,
                    "source": "primary",
                    "context_limit": _context_limit(primary_name, primary_model),
                }

        # Model Testing evidence: the complete snapshot (includes configured
        # primary) plus the routing candidate feed for direct-candidate callers.
        tested_by_provider: dict[str, list[str]] = {}
        for source in (self._model_candidates, self._tested_available):
            for provider_name, models in source.items():
                bucket = tested_by_provider.setdefault(provider_name, [])
                for model in models:
                    if model and model not in bucket:
                        bucket.append(model)
        provider_order: list[str] = []
        if primary_pair[0]:
            provider_order.append(primary_pair[0])
        for name, _provider in self._ordered_candidates(include_all=True):
            if name and name not in provider_order:
                provider_order.append(name)
        for name in tested_by_provider:
            if name not in provider_order:
                provider_order.append(name)
        tested_pairs: list[tuple[str, str]] = []
        for provider_name in provider_order:
            if not provider_name or provider_name == "dummy":
                continue
            for model in tested_by_provider.get(provider_name, []):
                pair = (provider_name, model)
                if pair not in tested_pairs:
                    tested_pairs.append(pair)
        tested_set = set(tested_pairs)
        fallback_enabled = bool(self._fallback_settings.get("enabled", True))

        ordered: list[tuple[str, str, str]] = []
        seen: set[tuple[str, str]] = set()
        if primary is not None and primary_pair in tested_set:
            ordered.append((primary["provider"], primary["model"], "primary"))
            seen.add(primary_pair)
        if fallback_enabled:
            for provider_name, model in tested_pairs:
                pair = (provider_name, model)
                if pair in seen:
                    continue
                seen.add(pair)
                ordered.append((provider_name, model, "tested_pool"))

        metrics_by_provider = self._metrics.snapshot()
        models: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        for provider_name, model, source in ordered:
            reason = ""
            provider = self._registry.get(provider_name)
            if provider is None:
                reason = "not_registered"
            else:
                try:
                    enabled = bool(getattr(provider, "is_enabled", True))
                except Exception:  # noqa: BLE001
                    enabled = False
                if not enabled:
                    reason = "disabled"
                else:
                    skip = self._skip_reason_token(
                        provider_name, provider, needs_tools, needs_json,
                    )
                    if skip:
                        reason = skip
                    elif self._model_unavailable(provider_name, model, needs_tools):
                        from backend.ai.providers.manager.health import ProviderHealthState

                        state = self._health.model_state(provider_name, model)
                        if self._model_tool_incompatible(provider_name, model):
                            reason = "tool_incompatible"
                        elif state == ProviderHealthState.QUARANTINED:
                            reason = "quarantined"
                        elif state == ProviderHealthState.COOLING_DOWN:
                            reason = "cooling_down"
                        else:
                            reason = "model_unavailable"
            if reason:
                skipped.append({
                    "provider": provider_name, "model": model, "reason": reason,
                })
                continue
            metrics = metrics_by_provider.get(provider_name) or {}
            requests = int(metrics.get("requests", 0) or 0)
            models.append({
                "provider": provider_name,
                "model": model,
                "source": source,
                "context_limit": _context_limit(provider_name, model),
                "average_latency_s": (
                    round(float(metrics.get("average_latency", 0.0) or 0.0), 3)
                    if requests else 0.0
                ),
                "success_rate": (
                    round(float(metrics.get("success_rate", 1.0) or 1.0), 4)
                    if requests else 1.0
                ),
                "requests": requests,
            })
            if len(models) >= limit:
                break
        return {
            "primary": primary,
            "models": models,
            "skipped": skipped[:16],
            "fallback_enabled": fallback_enabled,
        }

    async def _call_once(
        self,
        provider: BaseProvider,
        messages: list[dict[str, Any]],
        kwargs: dict[str, Any],
        model: str = "",
    ) -> ProviderResponse:
        """Call a provider exactly once (bounded). Never raises.

        Hard exceptions are converted into a structured ``success=False``
        response with a ``failure_type`` so the routing machine can classify
        and cooldown without ever leaking an exception upward. A non-empty
        ``model`` override is forwarded to the provider adapter (used by the
        model-level candidate pool); the configured default is used otherwise.
        """
        name = self._safe_provider_name(provider)
        start = time.perf_counter()
        task_trace(
            "provider_request_start", provider=name,
            model=model or self._effective_model(provider) or "-",
            request_size=sum(len(str(m.get("content", ""))) for m in messages),
            timeout_s=_PROVIDER_RPC_TIMEOUT,
        )
        try:
            call_kwargs = dict(kwargs)
            if model:
                call_kwargs["model"] = model
            response = await guarded_await(
                provider.chat(messages, **call_kwargs),
                name=f"provider:chat:{name or 'unknown'}",
                timeout=_PROVIDER_RPC_TIMEOUT,
            )
            latency = time.perf_counter() - start
            self._metrics.record(name, latency=latency, error="" if response.success else (response.text or "")[:200])
            if model and isinstance(response.metadata, dict):
                meta = dict(response.metadata)
                meta.setdefault("requested_model", model)
                response = replace(response, metadata=meta)
            raw = (response.text or "").strip().lower()
            task_trace(
                "provider_response", provider=name,
                model=model or self._effective_model(provider) or "-",
                success="true" if response.success else "false", elapsed_ms=int(latency * 1000),
                output_category=("json" if raw.startswith("{") else "null" if raw in {"null", "json null"} else "prose" if raw else "empty"),
                response_length=len(response.text or ""),
                failure_category="" if response.success else self._failure_type(response),
                error_detail="" if response.success else bound_text(response.text, 160),
            )
            return response
        except asyncio.TimeoutError as exc:
            latency = time.perf_counter() - start
            self._metrics.record(name, latency=latency, error=f"timeout: {exc}")
            logger.warning("ProviderManager: '%s' timed out during chat", name)
            attempted = model or self._effective_model(provider)
            task_trace(
                "provider_response", provider=name, model=attempted or "-",
                success="false", elapsed_ms=int(latency * 1000), output_category="empty",
                response_length=0, response_preview="", failure_category="timeout",
                error_detail=bound_text(str(exc), 200),
            )
            # The candidate that actually timed out must stay identifiable: a
            # later health decision must never fall back to the configured
            # default model when a non-default candidate was being tried.
            meta: dict[str, Any] = {"failure_type": "timeout", "error": str(exc)}
            if model:
                meta["requested_model"] = model
            return ProviderResponse(
                text=f"Request timed out: {exc}",
                provider_name=name,
                success=False,
                metadata=meta,
            )
        except Exception as exc:
            latency = time.perf_counter() - start
            self._metrics.record(name, latency=latency, error=f"{type(exc).__name__}: {exc}")
            logger.warning("ProviderManager: '%s' crashed during chat: %s", name, exc)
            attempted = model or self._effective_model(provider)
            task_trace(
                "provider_response", provider=name, model=attempted or "-",
                success="false", elapsed_ms=int(latency * 1000), output_category="empty",
                response_length=0, response_preview="", failure_category="network",
                error_detail=bound_text(f"{type(exc).__name__}: {exc}", 200),
            )
            meta = {"failure_type": "network", "error": f"{type(exc).__name__}: {exc}"}
            if model:
                meta["requested_model"] = model
            return ProviderResponse(
                text=f"Request failed: {type(exc).__name__}: {exc}",
                provider_name=name,
                success=False,
                metadata=meta,
            )

    async def _attempt_with_retry(
        self,
        provider: BaseProvider,
        messages: list[dict[str, Any]],
        kwargs: dict[str, Any],
        model: str = "",
        *,
        probe: "_AmbiguityProbe | None" = None,
        sibling_ahead: bool = False,
    ) -> ProviderResponse:
        """Attempt one (provider, model) with at most ``_MAX_RETRIES`` retries.

        Applies the per-provider concurrency semaphore for the whole
        attempt. On success the provider is marked healthy. On failure the
        provider's health state is updated (cooldown/disabled) so the caller
        advances to the next candidate. A non-empty ``model`` override is
        passed through to the provider adapter; the provider's configured
        default model is used otherwise.

        ``_MAX_RETRIES`` is the SAME-MODEL retry budget: a retryable transient
        failure retries after a short backoff, and a rate limit retries only
        when its Retry-After is short enough to wait out. A model CANDIDATE
        fallback is driven by ``chat()``'s candidate loop instead and never
        consumes this budget, so one model is never hammered to make the rest
        of the pool reachable.
        """
        name = self._safe_provider_name(provider)
        # The model this attempt actually asks for — carried explicitly through
        # every failure decision instead of being re-derived from response
        # metadata, which a timeout/exception response may not carry.
        current_model = model or self._effective_model(provider)
        label = current_model or "-"
        async with self._health.acquire(name):
            logger.info("AI_PROVIDER_ATTEMPT provider=%s model=%s attempt=1", name, label)
            response = await self._call_once(provider, messages, kwargs, model)
            retries_used = 0
            while not response.success and retries_used < _MAX_RETRIES:
                ftype = self._failure_type(response)
                wait = self._retry_after_seconds(response)
                if ftype in RETRYABLE_FAILURES:
                    # After a short backoff, so a burst cannot hammer upstream.
                    await asyncio.sleep(_RETRY_BACKOFF_SECONDS)
                    reason = "transient"
                elif ftype == "rate_limited" and 0 < wait <= _RATE_LIMIT_MAX_WAIT_SECONDS:
                    # A brief Retry-After is worth waiting out; a long one would
                    # stall the request, so the caller fails over instead.
                    await asyncio.sleep(wait)
                    reason = "rate_limit_window"
                else:
                    break
                retries_used += 1
                logger.info(
                    "AI_PROVIDER_ATTEMPT provider=%s model=%s attempt=%d reason=%s",
                    name, label, retries_used + 1, reason,
                )
                response = await self._call_once(provider, messages, kwargs, model)

            if response.success:
                self._record_model_success(name, current_model)
                self._note_response_quality(name, response, kwargs)
                if retries_used:
                    logger.info(
                        "AI_PROVIDER_FAILURE provider=%s model=%s category=RETRY_RECOVERED",
                        name, label,
                    )
                    return self._with_retry_metadata(response, retries_used)
                return response

            ftype = self._failure_type(response)
            logger.warning(
                "AI_PROVIDER_FAILURE provider=%s model=%s category=%s retryable=%s",
                name, label, ftype, ftype in RETRYABLE_FAILURES,
            )
            self._apply_failure(
                name, ftype, response, current_model,
                probe=probe, sibling_ahead=sibling_ahead,
            )
            # A retry DID happen — stamp it so a later fallback success (or
            # the terminal failure) reports the true same-model retry count.
            if retries_used:
                return self._with_retry_metadata(response, retries_used)
            return response

    def _record_model_success(self, name: str, model: str) -> None:
        """A served request proves BOTH the provider and that model healthy."""
        self._health.record_success(name)
        self._health.record_model_success(name, model)
        self._provider_model_failures.pop(name, None)

    @staticmethod
    def _retry_after_seconds(response: ProviderResponse) -> float:
        """Provider-advertised Retry-After in seconds, 0 when absent/invalid."""
        try:
            return max(0.0, float((response.metadata or {}).get("retry_after", 0) or 0))
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _failure_type(response: ProviderResponse) -> str:
        meta = response.metadata or {}
        if meta.get("failure_type"):
            return str(meta["failure_type"])
        status = meta.get("http_status")
        if status == 429:
            return "rate_limited"
        if status in (401, 403):
            return "auth"
        if status == 404:
            return "model_not_found"
        if isinstance(status, int) and 500 <= status < 600:
            return "server"
        if isinstance(status, int) and 400 <= status < 500:
            return "request"
        return meta.get("error_type") or "unknown"

    @staticmethod
    def _has_no_usable_output(response: ProviderResponse) -> bool:
        """True when a "successful" response carries no usable execution output.

        Covers an empty response (no text, no tool call) and a response
        whose tool calls are ALL malformed (unparsable arguments). Both are
        structured-output failures — never a usable answer for the
        execution layer.
        """
        if response.text:
            return False
        calls = response.tool_calls or []
        if not calls:
            return True
        return all(bool(c.get("malformed_arguments")) for c in calls)

    def _apply_failure(
        self, name: str, ftype: str, response: ProviderResponse, model: str = "",
        *, probe: "_AmbiguityProbe | None" = None, sibling_ahead: bool = False,
    ) -> None:
        """Apply a failure at the SCOPE its own evidence supports.

        A dead, slow or model-throttled single model cools down that
        ``(provider, model)`` pair only. Provider/account-level evidence
        (auth or an account/billing quota) keeps the existing provider-wide
        circuit breaker — and never fires the same possibly-exhausted quota at
        every sibling model.

        An HTTP 429 whose scope the response does not establish gets the
        bounded middle ground: ONE tentative model cooldown plus ONE sibling
        probe per ``chat()`` invocation (``probe``/``sibling_ahead``). If that
        sibling also answers 429, the budget is already spent and the normal
        provider-wide cooldown applies from that second piece of evidence.
        """
        meta = response.metadata or {}
        provider = self._registry.get(name)
        effective_model = (
            model
            or str(meta.get("requested_model") or "")
            or (self._effective_model(provider) if provider is not None else "")
        )
        if ftype in AUTH_FAILURES:
            self._health.mark_disabled(name)
            return
        if ftype in ("request", "model_not_found"):
            # Permanent configuration/request errors (e.g. a model name the
            # API does not recognize). Never retried, never cooled down — the
            # caller advances to the next fallback candidate deterministically.
            if ftype == "model_not_found":
                dead = str(meta.get("model") or "") or effective_model
                if dead:
                    self._mark_model_unavailable(name, dead)
                # The adapter's failure metadata carries the override model
                # when the candidate pool supplied one.
                override = str(meta.get("requested_model") or "")
                if override:
                    self._mark_model_unavailable(name, override)
            logger.warning(
                "provider-health: '%s' config/request error (%s) — not cooling down",
                name, ftype,
            )
            return
        retry_after: float | None = None
        if ftype == "rate_limited":
            try:
                retry_after = float(meta.get("retry_after", DEFAULT_COOLDOWN_SECONDS))
            except (TypeError, ValueError):
                retry_after = DEFAULT_COOLDOWN_SECONDS
            scope = classify_rate_limit_scope(
                {**meta, "text": response.text or ""}, effective_model
            )
            # The scope the evidence supports, logged BEFORE the cooldown is
            # applied: the line that follows (PROVIDER_MODEL_COOLDOWN,
            # PROVIDER_AMBIGUOUS_429_PROBE or PROVIDER_COOLDOWN) states which
            # scope was actually used.
            logger.info(
                "AI_RATE_LIMIT_CLASSIFIED provider=%s model=%s scope=%s retry_after=%.1fs",
                name, effective_model or "-", scope, retry_after,
            )
            if scope == "model" and effective_model:
                self._mark_model_cooling(name, effective_model, retry_after, ftype)
                return
            if (
                scope == "unknown"
                and effective_model
                and sibling_ahead
                and probe is not None
                and probe.consume(name)
            ):
                # The 429 proves nothing about its scope. Cooling the WHOLE
                # provider would disable healthy siblings; firing the same
                # possibly-exhausted quota at every sibling is equally wrong.
                # Cool only this pair and let ONE sibling settle the question.
                self._mark_model_cooling(name, effective_model, retry_after, ftype)
                logger.info(
                    "PROVIDER_AMBIGUOUS_429_PROBE provider=%s model=%s",
                    name, effective_model,
                )
                return
            self._health.record_failure(name, ftype, retry_after)
            return
        if effective_model:
            # With no sibling model to protect, a transient failure IS the
            # provider's state — keep the pre-existing provider-wide penalty.
            siblings = (
                [mid for mid in self._candidate_models(provider) if mid and mid != effective_model]
                if provider is not None else []
            )
            if not siblings:
                self._health.record_failure(name, ftype, retry_after)
                return
            self._mark_model_cooling(name, effective_model, None, ftype)
            self._escalate_if_provider_wide(name, effective_model, ftype, retry_after)
            return
        # No identifiable model to scope the failure to: provider-wide, as before.
        self._health.record_failure(name, ftype, retry_after)

    def _note_response_quality(
        self,
        name: str,
        response: ProviderResponse,
        kwargs: dict[str, Any],
    ) -> None:
        """Record an HTTP-success-but-semantically-empty response.

        A provider that returns ``success=True`` with no text and no tool call
        while tools were requested is a semantic failure (the same signal that
        produces ``action=none`` downstream). It is logged and fed into the
        quality metrics (lowering the router score) but NOT cooled down — a
        single empty response is recovered by the dispatcher's own bounded
        retry.
        """
        if not kwargs.get("tools"):
            return
        ok = bool(response.text or any(
            not c.get("malformed_arguments") for c in (response.tool_calls or [])
        ))
        self._metrics.record_quality(name, ok)
        if not ok:
            logger.info(
                "PROVIDER_RESPONSE_INVALID provider=%s reason=empty_or_malformed_with_tools",
                name,
            )

    @staticmethod
    def _with_retry_metadata(response: ProviderResponse, retry_count: int) -> ProviderResponse:
        meta = dict(response.metadata or {})
        meta["ai_retry_count"] = retry_count
        return replace(response, metadata=meta)

    def health_snapshot(self) -> dict[str, Any]:
        """Return per-provider cooldown/disabled state for observability."""
        return self._health.snapshot()

    def reset_state(self, provider: str) -> dict[str, Any]:
        """Read-only recovery info for one provider.

        Surfaces only what the health tracker can actually prove:
        availability, state, the normalized failure category that triggered
        the current recovery, and any remaining cooldown/quarantine time.
        Providers expose NO quota/credit-reset metadata, so this NEVER
        fabricates a reset window — an unknown or healthy provider simply
        reports ``available=True`` with zero remaining time.
        """
        health = self._health
        return {
            "provider": provider,
            "available": health.is_available(provider),
            "state": health.state(provider),
            "reason": health.last_failure_category(provider),
            "cooldown_remaining_s": round(health.cooldown_remaining(provider), 1),
            "quarantine_remaining_s": round(health.quarantine_remaining(provider), 1),
        }

    async def _fallback(
        self,
        messages: list[dict[str, Any]],
        failures: list[str] | None = None,
        matrix: list[dict[str, Any]] | None = None,
        retries: int = 0,
        attempted: list[dict[str, Any]] | None = None,
        configured_primary: tuple[str, str] | None = None,
        routing: dict[str, Any] | None = None,
        automatic_fallback_attempted: bool = False,
        **kwargs: Any,
    ) -> ProviderResponse:
        """Terminal exhaustion — honest failure built by the manager.

        NO provider (and never the Dummy provider) is invoked here: when
        every real eligible candidate failed, the manager returns its own
        ``success=False`` response with the preserved failure matrix,
        per-candidate errors, the exact attempt order, and true retry count.
        Nothing is fabricated, nothing is executed, nothing is persisted.
        """
        from backend.ai.task_model_routing import (
            ROUTING_REASON_NO_CANDIDATE,
            ROUTING_REASON_REQUEST_FAILED,
        )

        errors = list(failures or [])
        matrix = list(matrix or [])
        # Manual routing: the shared tested-model pool is the only source of
        # alternatives. It is genuine exhaustion only when at least one shared
        # candidate was actually attempted and failed; otherwise the primary
        # was the only allowed candidate.
        if routing is not None and automatic_fallback_attempted:
            reason = ROUTING_REASON_REQUEST_FAILED
            exhausted = True
        elif routing is not None:
            reason = ROUTING_REASON_NO_CANDIDATE
            exhausted = False
        else:
            reason = "all_providers_failed"
            exhausted = True
        if errors:
            detail = "; ".join(errors)
        elif any(
            entry.get("reason") == "attempted_in_this_execution" for entry in matrix
        ):
            # Every eligible pair was already tried by THIS execution: that is
            # an exhausted pool, not an unexplained failure.
            detail = "every eligible model was already attempted in this execution"
        else:
            detail = "no additional provider error information"
        skipped_reasons = sorted({
            str(entry.get("reason"))[:80]
            for entry in matrix
            if entry.get("outcome") == "skipped" and entry.get("reason")
        })[:8]
        logger.warning(
            "AI_CANDIDATES_EXHAUSTED failed=%d skipped=%d error_entries=%d "
            "category=all_providers_failed reasons=%s",
            sum(1 for entry in matrix if entry.get("outcome") == "failed"),
            sum(1 for entry in matrix if entry.get("outcome") == "skipped"),
            len(errors),
            ",".join(skipped_reasons) or "-",
        )
        task_trace(
            "provider_fallback_exhausted", providers_tried=len(errors),
            final_category="all_providers_failed", final_error=bound_text(detail, 240),
        )
        manual_failure = (
            {"reason": reason, "failure_reason": reason}
            if routing is not None else {}
        )
        return ProviderResponse(
            text=f"All AI providers failed. Last error: {detail}",
            provider_name="",
            success=False,
            metadata={
                "fallback": True,
                "emergency": True,
                "fallback_exhausted": exhausted,
                **manual_failure,
                "exhaustion_reasons": skipped_reasons,
                "errors": errors,
                "provider_matrix": list(matrix or []),
                "fallback_chain_tried": list(self._fallback_chain),
                "ai_retry_count": int(retries or 0),
                "attempted_candidates": list(attempted or []),
                "configured_primary_provider": (
                    (configured_primary or ("", ""))[0] or None
                ),
                "configured_primary_model": (
                    (configured_primary or ("", ""))[1] or None
                ),
            },
        )

    def _fallback_vision(self, messages: list[dict[str, Any]], images: list[bytes], **kwargs: Any) -> ProviderResponse:
        return ProviderResponse(
            text="All AI providers failed. Last error: no healthy vision provider",
            provider_name="",
            success=False,
            metadata={"fallback": True, "emergency": True, "fallback_exhausted": True},
        )

    def _fallback_stream(self, messages: list[dict[str, Any]], **kwargs: Any) -> Iterator[ProviderResponse]:
        yield ProviderResponse(
            text="All AI providers failed. Last error: no healthy streaming provider",
            provider_name="",
            success=False,
            metadata={"fallback": True, "emergency": True, "fallback_exhausted": True},
        )



    def _load_env_fallback_chain(self) -> None:
        import os
        chain_str = os.getenv("AI_PROVIDER_FALLBACK", "")
        if chain_str:
            self._fallback_chain = [p.strip() for p in chain_str.split(",") if p.strip()]
            logger.info("ProviderManager: fallback chain = %s", self._fallback_chain)


