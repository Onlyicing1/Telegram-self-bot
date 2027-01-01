"""
Durable publication of Test Modules' proven model candidates.

``ProviderManager``'s candidate pool is deliberately in-memory: the Test Modules
run proves which ``(provider, model)`` pairs answer, and the router then uses
that proof for the rest of the process. The gap this module closes is the
process boundary: every restart/redeploy starts with an EMPTY pool, so a
production request sees only each provider's configured default model (the
``models=1`` production log line) even though the last Test Modules run proved a
much larger set.

The pool is persisted as ONE bounded ``bot_settings`` JSON document — the same
generic document entry point the Test Modules snapshot already uses, so no
schema change and no new database object. It is NOT a live-availability claim:

* only a COMPLETE Test Modules run may overwrite the document; a partial run
  (overall timeout, cancelled, interrupted) publishes nothing, so it can never
  shrink a complete pool;
* a document older than :data:`MAX_AGE_S` is refused — stale results are never
  restored as current availability;
* every restored candidate is still re-proven by the router's own live attempt:
  a failing pair is cooled down or marked unavailable by the EXISTING
  ``ProviderManager`` health rules, and the router continues with the remaining
  candidates;
* only providers registered in THIS process are populated, so a removed or
  renamed provider leaves no stale candidate reference behind.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

#: Durable document key (``bot_settings``). Versioned like the Test Modules
#: snapshot so an older shape can never be read as this one.
POOL_KEY = "ai_model_candidates:v1"
SCHEMA_VERSION = 1

#: Freshness contract. A candidate set older than this is not restored at all;
#: within it, routing still revalidates each candidate with a real attempt.
MAX_AGE_S = 24 * 60 * 60.0

#: Bounds: a document is data from the store, never an unbounded provider list.
MAX_PROVIDERS = 32
MAX_MODELS_PER_PROVIDER = 256
MAX_MODEL_CHARS = 200

#: Clock skew tolerated on ``published_at`` (a future timestamp is not "fresh").
_FUTURE_SKEW_S = 300.0

#: Rewrite an identical feed once the stored publication is within this margin
#: of MAX_AGE_S, so the freshness contract is preserved without resending the
#: same document on every complete Test Modules run.
_REFRESH_AFTER_S = MAX_AGE_S - 3600.0

#: Last successful write for this process: (writer, semantic signature, time).
#: A failed write is never remembered, so the next publish retries it.
_last_publish: tuple[object, str, float] | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _clean_model(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    model = " ".join(value.split())
    return model[:MAX_MODEL_CHARS]


def _clean_feed(feed: Any, *, keep_empty: bool) -> dict[str, list[str]]:
    cleaned_feed: dict[str, list[str]] = {}
    if not isinstance(feed, dict):
        return cleaned_feed
    for index, (name, models) in enumerate(feed.items()):
        if index >= MAX_PROVIDERS:
            break
        provider = str(name or "").strip()
        if not provider or provider == "dummy" or not isinstance(models, list):
            continue
        cleaned: list[str] = []
        for raw in models[:MAX_MODELS_PER_PROVIDER]:
            model = _clean_model(raw)
            if model and model not in cleaned:
                cleaned.append(model)
        if cleaned or keep_empty:
            cleaned_feed[provider] = cleaned
    return cleaned_feed


def build_document(
    feed: dict[str, list[str]],
    *,
    tested_available: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """The bounded durable shape of one COMPLETE candidate feed.

    Providers with an empty list are kept on purpose: restoring the document
    clears those providers instead of leaving an older, longer list in memory.
    """
    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "published_at": _now().isoformat(),
        "providers": _clean_feed(feed, keep_empty=True),
    }
    if tested_available is not None:
        document["tested_available"] = _clean_feed(tested_available, keep_empty=False)
    return document


def _parse_document_full(
    raw: str,
) -> tuple[dict[str, list[str]], dict[str, list[str]], str]:
    try:
        document = json.loads(raw)
    except (TypeError, ValueError):
        return {}, {}, "malformed"
    if not isinstance(document, dict):
        return {}, {}, "malformed"
    if document.get("schema_version") != SCHEMA_VERSION:
        return {}, {}, "unsupported_version"
    published = document.get("published_at")
    if not isinstance(published, str) or not published.strip():
        return {}, {}, "malformed"
    try:
        stamp = datetime.fromisoformat(published)
    except (TypeError, ValueError):
        return {}, {}, "malformed"
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    age = (_now() - stamp).total_seconds()
    if age < -_FUTURE_SKEW_S:
        return {}, {}, "malformed"
    if age > MAX_AGE_S:
        return {}, {}, "stale"

    providers = document.get("providers")
    if not isinstance(providers, dict):
        return {}, {}, "malformed"
    pool = _clean_feed(providers, keep_empty=True)
    if not pool:
        return {}, {}, "empty"
    tested = _clean_feed(document.get("tested_available"), keep_empty=False)
    return pool, tested, ""


def _parse_document(raw: str) -> tuple[dict[str, list[str]], str]:
    pool, _tested, reason = _parse_document_full(raw)
    return pool, reason


def _semantic_signature(document: dict[str, Any]) -> str:
    """The published candidate content, excluding its freshness timestamp."""
    content = dict(document)
    content.pop("published_at", None)
    return json.dumps(content, separators=(",", ":"), sort_keys=True, default=str)


async def publish(
    feed: dict[str, list[str]],
    *,
    tested_available: dict[str, list[str]] | None = None,
) -> bool:
    """Persist one complete feed. True only when the durable write landed.

    A failure never changes in-memory routing (the caller already armed the
    live ``ProviderManager``); it only means the next restart falls back to the
    previous document. An identical feed is not retransmitted while the last
    successful publication is comfortably fresh; it is rewritten before its
    MAX_AGE_S boundary so the freshness contract stays intact.
    """
    global _last_publish
    try:
        from backend.db import client as db_client

        document = build_document(feed, tested_available=tested_available)
        payload = json.dumps(document, separators=(",", ":"), sort_keys=True)
        writer = db_client.settings_document_write
        signature = _semantic_signature(document)
        now = time.monotonic()
        cached = _last_publish
        if (
            cached is not None
            and cached[0] is writer
            and cached[1] == signature
            and now - cached[2] < _REFRESH_AFTER_S
        ):
            models = sum(len(models) for models in document["providers"].values())
            logger.info(
                "CANDIDATE_POOL_PUBLISH_SKIPPED providers=%d models=%d reason=unchanged",
                len(document["providers"]), models,
            )
            return True
        saved = await writer(POOL_KEY, payload)
    except Exception as exc:  # noqa: BLE001 — persistence never breaks a run
        logger.warning("CANDIDATE_POOL_PUBLISH_FAILED error=%s", type(exc).__name__)
        return False
    if not saved:
        models = sum(len(models) for models in document["providers"].values())
        logger.info(
            "CANDIDATE_POOL_PUBLISHED providers=%d models=%d saved=%s",
            len(document["providers"]), models, False,
        )
        return False
    _last_publish = (writer, signature, now)
    models = sum(len(models) for models in document["providers"].values())
    logger.info(
        "CANDIDATE_POOL_PUBLISHED providers=%d models=%d saved=%s",
        len(document["providers"]), models, True,
    )
    return True


async def load_with_tested() -> tuple[dict[str, list[str]], dict[str, list[str]], str]:
    """Read the durable pool and Model Testing evidence."""
    try:
        from backend.db import client as db_client

        raw, readable = await db_client.settings_document_state(POOL_KEY)
    except Exception as exc:  # noqa: BLE001 — an unreadable store is not "empty"
        logger.warning("CANDIDATE_POOL_READ_FAILED error=%s", type(exc).__name__)
        return {}, {}, "unavailable"
    if not readable:
        return {}, {}, "unavailable"
    if not raw:
        return {}, {}, "missing"
    return _parse_document_full(raw)


async def load() -> tuple[dict[str, list[str]], str]:
    """Read the durable pool: ``(pool, reason)`` with ``reason == ""`` on success."""
    pool, _tested, reason = await load_with_tested()
    return pool, reason


async def restore(manager: Any) -> dict[str, Any]:
    """Populate the live manager from the durable pool.

    Called ONCE by ``RuntimeSupervisor`` after the boot AI configuration, before
    the update run loop starts. Only providers this process actually registered
    are populated; every other entry is ignored rather than kept as a stale
    reference. The returned status is what the supervisor logs, so an absent,
    stale or unreadable document is explicit — never a silent empty pool.
    """
    pool, tested, reason = await load_with_tested()
    if not pool:
        logger.info("CANDIDATE_POOL_RESTORE status=%s", reason or "empty")
        return {"status": reason or "empty", "providers": 0, "models": 0}

    try:
        registered = set(manager.list_providers())
    except Exception:  # noqa: BLE001 — a manager without the API cannot be fed
        registered = set()
    applied = 0
    models = 0
    for name, model_ids in pool.items():
        if name not in registered:
            continue
        manager.set_model_candidates(name, list(model_ids))
        applied += 1
        models += len(model_ids)
    tested_setter = getattr(manager, "replace_tested_models", None)
    if callable(tested_setter):
        tested_setter({name: ids for name, ids in (tested or pool).items() if name in registered})
    status = "restored" if applied else "no_registered_provider"
    logger.info(
        "CANDIDATE_POOL_RESTORE status=%s providers=%d models=%d",
        status, applied, models,
    )
    return {"status": status, "providers": applied, "models": models}
