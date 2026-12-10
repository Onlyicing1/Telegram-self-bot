"""Immutable provider/model routing for durable Taskloom occurrences.

``ai_tasks.model_routing`` is the owner's provider/model choice for one task.
An occurrence keeps a COPY of that configuration from the moment it is
created, so a later task edit can never rewrite the route of an occurrence
that already exists, retries, or resumes.

This module only parses, bounds and compares configuration. ``ProviderManager``
remains the sole authority for provider selection, fallback ordering, retries
and cooldowns; nothing here calls a provider or invents a model.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterator

#: One bounded JSON document. The occurrence column is an object; the bound
#: keeps a malformed or hostile value from reaching routing.
MAX_ROUTING_BYTES = 4096
MAX_FALLBACK_CANDIDATES = 8
MAX_TEXT_CHARS = 200

ROUTING_VERSION = 1
SCOPE_SAME_PROVIDER = "same_provider"
SCOPE_ANY_PROVIDER = "any_provider"
_MANUAL_MODES = frozenset({"manual", "manual_provider"})
_INHERIT_MODES = frozenset({"", "inherit", "default", "global"})
_ANY_SCOPE_WORDS = frozenset(
    {"any", "all", "any_provider", "cross_provider", "cross-provider", "global"}
)
_SAME_SCOPE_WORDS = frozenset(
    {"", "same", "same_provider", "same-provider", "provider", "manual"}
)


def _text(value: Any, *, lower: bool = False) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = " ".join(value.split())[:MAX_TEXT_CHARS]
    return cleaned.lower() if lower else cleaned


def _scope_word(value: Any) -> str:
    word = _text(value, lower=True)
    if word in _ANY_SCOPE_WORDS:
        return SCOPE_ANY_PROVIDER
    if word in _SAME_SCOPE_WORDS:
        return SCOPE_SAME_PROVIDER
    return SCOPE_SAME_PROVIDER


def _candidate(value: Any, primary_provider: str) -> tuple[str, str] | None:
    """One ``(provider, model)`` fallback candidate, or None when unusable."""
    if isinstance(value, str):
        text = _text(value)
        if not text:
            return None
        if ":" in text:
            provider, _, model = text.partition(":")
            provider = _text(provider, lower=True)
            return (provider or primary_provider, _text(model))
        return (primary_provider, text)
    if not isinstance(value, dict):
        return None
    provider = _text(
        value.get("provider") or value.get("provider_name") or value.get("name"),
        lower=True,
    )
    model = _text(value.get("model") or value.get("model_id"))
    if not provider and not model:
        return None
    return (provider or primary_provider, model)


def normalize_model_routing(raw: Any) -> dict[str, Any]:
    """Return the canonical, bounded routing document.

    ``{}`` means "no task-level route": execution keeps the existing global
    provider selection. A manual route always names its provider; a model may
    be empty, which means that provider's configured default.

    The parser accepts the flat fallback keys a live/older row may carry
    (``fallback_enabled`` / ``fallback_scope`` / ``fallback_candidates``) as
    well as the canonical nested ``fallback`` object. Unknown keys are
    ignored, never interpreted; an unusable candidate is dropped, never
    replaced by an invented model.
    """
    if not isinstance(raw, dict) or not raw:
        return {}
    mode = _text(raw.get("mode") or raw.get("routing_mode"), lower=True)
    if mode in _INHERIT_MODES and mode:
        return {}
    provider = _text(
        raw.get("provider") or raw.get("manual_provider") or raw.get("primary_provider"),
        lower=True,
    )
    model = _text(raw.get("model") or raw.get("primary_model"))
    if mode and mode not in _MANUAL_MODES:
        # An unknown mode is still usable when it names a provider; otherwise
        # it is not a route at all.
        if not provider:
            return {}
    if not provider:
        return {}

    fallback = raw.get("fallback")
    if isinstance(fallback, dict):
        enabled_raw = fallback.get("enabled")
        scope_raw = fallback.get("scope")
        candidates_raw = fallback.get("candidates")
    else:
        enabled_raw = raw.get("fallback_enabled")
        scope_raw = raw.get("fallback_scope", raw.get("scope"))
        candidates_raw = raw.get("fallback_candidates", raw.get("candidates"))
    enabled = enabled_raw is True
    scope = _scope_word(scope_raw)

    candidates: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    if isinstance(candidates_raw, list):
        for item in candidates_raw[:MAX_FALLBACK_CANDIDATES]:
            pair = _candidate(item, provider)
            if pair is None or pair in seen:
                continue
            # A fallback to the primary pair is the primary itself; it is not
            # a second attempt and is never listed twice.
            if pair == (provider, model):
                continue
            seen.add(pair)
            candidates.append({"provider": pair[0], "model": pair[1]})

    return {
        "version": ROUTING_VERSION,
        "mode": "manual",
        "provider": provider,
        "model": model,
        "fallback": {
            "enabled": enabled,
            "scope": scope,
            "candidates": candidates,
        },
    }


def model_routing_error(raw: Any) -> str | None:
    """Return a bounded reason when a routing value cannot be stored."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        return "model routing must be an object"
    try:
        encoded = json.dumps(raw, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return "model routing must be JSON-serializable"
    if len(encoded.encode("utf-8")) > MAX_ROUTING_BYTES:
        return f"model routing exceeds {MAX_ROUTING_BYTES} UTF-8 bytes"
    return None


@dataclass(frozen=True)
class RoutingPlan:
    """The exact candidate order one execution may use.

    ``fallback.candidates`` is already filtered to the owner's scope and
    de-duplicated against the primary pair. An enabled fallback with no
    candidate is an explicit state: the primary is the only allowed route.
    """

    provider: str
    model: str
    fallback_enabled: bool
    scope: str
    candidates: tuple[tuple[str, str], ...]
    configured_candidate_count: int
    out_of_scope: int

    @property
    def empty_fallback(self) -> bool:
        return self.fallback_enabled and not self.candidates

    def attempts(self) -> Iterator[tuple[str, str]]:
        yield (self.provider, self.model)
        yield from self.candidates

    def as_metadata(self) -> dict[str, Any]:
        """Bounded, secret-free evidence for a response or a log line."""
        return {
            "provider": self.provider,
            "model": self.model,
            "fallback_enabled": self.fallback_enabled,
            "fallback_scope": self.scope,
            "fallback_candidate_count": len(self.candidates),
            "out_of_scope_candidates": self.out_of_scope,
            "empty_fallback": self.empty_fallback,
        }


def plan_from_routing(raw: Any) -> RoutingPlan | None:
    """Build the execution plan, or None when the task inherits global routing."""
    normalized = normalize_model_routing(raw)
    if not normalized:
        return None
    fallback = normalized["fallback"]
    provider = normalized["provider"]
    model = normalized["model"]
    primary = (provider, model)
    candidates: list[tuple[str, str]] = []
    out_of_scope = 0
    for entry in fallback["candidates"]:
        pair = (entry["provider"], entry["model"])
        if fallback["scope"] == SCOPE_SAME_PROVIDER and pair[0] != provider:
            out_of_scope += 1
            continue
        if pair == primary or pair in candidates:
            continue
        candidates.append(pair)
    return RoutingPlan(
        provider=provider,
        model=model,
        fallback_enabled=bool(fallback["enabled"]),
        scope=fallback["scope"],
        candidates=tuple(candidates) if fallback["enabled"] else (),
        configured_candidate_count=len(fallback["candidates"]),
        out_of_scope=out_of_scope,
    )


def effective_model_routing(occurrence: Any, task: Any) -> dict[str, Any]:
    """The occurrence's immutable snapshot, or the task row for legacy rows.

    A historical occurrence created before the column existed has ``{}``. It
    reads the task's current configuration without writing it back, so the
    stored snapshot is never rewritten. An occurrence WITH a snapshot always
    wins, even when the task was edited afterwards.
    """
    snapshot = getattr(occurrence, "model_routing", None)
    if isinstance(snapshot, dict) and snapshot:
        return normalize_model_routing(snapshot)
    current = getattr(task, "model_routing", None)
    return normalize_model_routing(current) if isinstance(current, dict) else {}
