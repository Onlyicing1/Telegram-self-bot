# Implementation Report — Shared Automatic Model Fallback and Recovery

**Date:** 2026-12-15

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), branch `main`

**Baseline commit:** `f6d6e6240ce088cd6c4e520aecb5ef1a403c35a8`

**Status:** implemented, tested and documented. No Supabase schema change,
migration or SQL was made. No Render setting, environment variable or
deployment was changed. No live provider or Telegram UI behavior is claimed as
verified here.

---

## 1. What changed

The existing `ProviderManager` now owns one shared automatic fallback and
recovery policy on top of the existing Model Testing results:

1. **Primary priority** — the explicitly selected model is attempted first.
   A healthy primary is never replaced. Manual and automatic routing order
   stay intact.
2. **Shared tested fallback pool** — Model Testing still publishes only live
   `AVAILABLE` results through `set_model_candidates` (and the durable
   `ai_model_candidates:v1` document restored at boot). `ProviderManager`
   now also appends that pool after a manual task route's configured primary
   and fallbacks, so a stored empty-fallback route such as Task #22 can use
   tested models without editing its task row. Untested, failed, cached,
   disabled, unavailable and quarantined models are never selected.
3. **Configurable per-model quarantine** — `ProviderHealthTracker` tracks
   consecutive failures per `(provider, model)`. Reaching the configured
   threshold quarantines only that pair for the configured duration; the
   model is skipped completely while quarantined and becomes eligible again
   when it expires. A confirmed success resets the streak. Provider-wide
   auth/quota/outage failures keep provider-wide scope; model-scoped rate
   limits and timeouts do not quarantine the whole provider.
4. **Bounded fallback** — each eligible pair is attempted at most once per
   request (outside the existing one-retry policy), repeats are excluded by
   `attempted_candidates`, and exhaustion returns the existing honest failure
   with the matrix and errors. A manual empty-fallback route reports
   `fallback_exhausted: true` only when the shared tested pool was actually
   attempted and failed.
5. **Settings UI** — Settings → AI → Model fallback exposes:
   - Automatic Fallback (default On);
   - Consecutive Failures Before Quarantine (default 5, range 1–20);
   - Quarantine Duration (default 600 s, range 1–86400 s).
   Values validate before writing, persist in the existing `bot_settings`
   JSON document `ai_automatic_fallback:v1`, apply to the live manager
   immediately, and load at startup through `RuntimeSupervisor`.

No second provider manager, scheduler, executor, retry system or database
object was added.

---

## 2. Exact files changed

| File | Change |
|---|---|
| `backend/ai/fallback_settings.py` | **New.** Validation, durable `bot_settings` persistence, in-memory runtime cache and live manager application. |
| `backend/ai/providers/manager/health.py` | Configurable policy; per-model failure streaks and quarantine state/expiry; success reset; provider quarantine uses the same configured policy. |
| `backend/ai/providers/manager/manager.py` | Applies fallback settings; appends the shared tested pool after configured manual routes when enabled; disables automatic expansion when off; precise quarantine skips; accurate exhaustion for shared-pool attempts; routing evidence includes automatic-fallback state. |
| `backend/ai/model_tester.py` | The existing candidate feed also publishes an `AVAILABLE` provider that was not present in the provider-status list (existing default-model exclusion and cached-result rejection stay unchanged). |
| `backend/bot/handlers/ai.py` | New Model Fallback panel, toggle action, threshold/duration inputs, registration and Settings link. |
| `backend/runtime/supervisor.py` | Loads the persisted fallback policy at boot before routing starts. |
| `AGENTS.md` | Documents the shared fallback system and Settings link. |
| `tests/test_automatic_model_fallback.py` | **New.** 13 focused regression tests. |
| `IMPLEMENTATION_REPORT.md` | This report (replaced). |

No SQL is needed: both the candidate pool and the new settings document use
the existing `bot_settings` key/value store through
`backend.db.client.settings_document_state` / `settings_document_write`.

---

## 3. Validation coverage

`tests/test_automatic_model_fallback.py` pins:

- healthy selected primary is always first and never replaced;
- failed primary triggers automatic fallback;
- every eligible Model Testing success can participate, including cross-provider;
- untested, failed and cached models are never selected;
- configured consecutive-failure threshold quarantines the model;
- quarantined models are skipped completely while other eligible models serve;
- primary becomes eligible again after quarantine expires;
- successful execution resets the consecutive-failure counter;
- model-scoped 429 quarantines only the model, while quota/auth failures keep
  provider scope;
- fallback exhaustion is bounded and reports accurate metadata;
- Task #22-style manual routing with an empty fallback list uses the shared
  tested pool without a task-row change;
- Automatic Fallback Off disables the shared pool;
- persisted settings round-trip, validate input, report write failures
  honestly and apply to the live manager;
- the Model Fallback panel and input validation render and save correctly.

Existing routing, candidate-pool, model-tester, provider-mesh and settings
tests stay green.

---

## 4. Commands and exact results

| Check | Result |
|---|---|
| `python3 -m compileall -q backend tests` | exit 0 |
| `git diff --check` | exit 0 |
| Full suite `python3 -m pytest -q` | **8,455 passed, 27 skipped, 3 warnings in 162.72 s** |
| `git status --short --branch` | clean on `main` after commit; remote verified separately |

No dependency, frontend build, environment, Render or Supabase change was
needed.

---

## 5. Known limits and unverified behavior

- **No live provider reliability was verified.** Tests use scripted providers
  and local doubles; no live provider calls, quota, latency or recovery were
  observed.
- **The Telegram UI was not opened interactively.** Panel and input handlers
  are covered by unit tests only.
- **Existing router contract kept:** a provider's configured/default model is
  still dropped from the published candidate feed because the router already
  tries that model first on its provider; all other proven `AVAILABLE` models
  enter the shared pool.
- **No deployment was performed.** Render state, environment variables and the
  connected Supabase project were not touched.
- **Quarantine is process-local in memory**, matching the existing provider
  health tracker. Settings persist across restarts; live failure counters and
  active quarantine timers start fresh on process start.
