# Implementation Report — Final Automatic Fallback UX and Runtime Contract

**Date:** 2026-12-17

> **Follow-up remediation (baseline `origin/main` `9216a89`)** — verified fixes
> for Task editor stale-version saves, Automatic Fallback persistence, and the
> shared model-catalog cache are documented in section 6 below.


**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS)

**Baseline:** `origin/main` `b058e10c1bd9151173006b21540c903280209fd9`

**Status:** implemented, tested, and documented. No database migration, Supabase
change, secret, deployment, scheduler, executor, ToolRegistry, or routing
system change was made. Live Telegram/provider behavior was not tested.

---

## 1. Requirement and result

Task creation, Task editing, and Update Bio may expose **only** the Automatic
Fallback on/off toggle for fallback behavior. Users never select, view, order,
scope, add, remove, or otherwise manage fallback models. The canonical manual
task route is now:

```json
{"mode": "manual", "provider": "<primary-provider>", "model": "<primary-model>", "fallback": true}
```

- **Automatic Fallback disabled** (task toggle off, or global switch off):
  only the primary model is attempted; failure is honest and no model switch
  happens.
- **Automatic Fallback enabled** (task toggle on and global switch on): the
  existing `ProviderManager` tries the primary and then eligible alternatives
  from the dynamic shared Model Testing `AVAILABLE` pool, bounded by the
  existing execution limit of 3 shared candidates per request.
- Alternatives exclude the primary, duplicates, untested/failed/unavailable
  models, disabled/missing-credential/unhealthy providers, cooling or
  quarantined providers/models, tool/JSON-incompatible models, and pairs
  already attempted in the same execution.
- The shared pool is discovered dynamically on each request. Newly eligible
  Model Testing models participate without editing the Task.
- Legacy stored `fallback_scope`/`fallbacks` fields are tolerated on read,
  ignored at runtime, and stripped by validated writes. They cannot
  reintroduce selectors or restrict the shared pool. No migration is needed.

## 2. Changes by file

| File | Change |
|---|---|
| `backend/ai/task_model_routing.py` | Removed fallback-list/scope fields, constants, validation, deduplication and ordering from canonical routing. Legacy input keys are ignored/stripped; `normalize_routing` returns only `{mode, provider, model, fallback}`. `routing_pairs` returns only the primary. `describe` shows `Automatic Fallback off/on (shared pool of Model Testing models)`. Existing primary catalog validation and error taxonomy preserved. |
| `backend/ai/task_wizard.py` | Removed `fallback_scope`, `fallback_entries`, `fallback_pick_provider` and fallback provider/model steps from `TaskDraft`. `draft_routing` and `build_candidate` emit only the canonical primary + toggle. `draft_from_task` ignores legacy lists. Review shows `Automatic Fallback: On/Off`. |
| `backend/bot/handlers/taskloom.py` | Deleted all fallback provider/model pages, lists, ordering controls, scope buttons and fallback-management callbacks. Model page shows only primary selection and the Automatic Fallback toggle. Legacy fallback callbacks/steps are refused or mapped to the single model page. Applied uniformly to creation, editing and Update Bio because they share this wizard path. |
| `backend/ai/providers/manager/manager.py` | Manual routing now uses only the primary plus the shared Model Testing pool when the task toggle and global switch are both on. Removed legacy configured fallback pairs and evidence fields (`configured_fallbacks`, `fallback_scope`). Shared candidates are dynamically discovered, primary-excluded, deduplicated and bounded at 3; existing eligibility/health/capability/tool checks and diagnostics remain. Exhaustion is reported truthfully. |
| `AGENTS.md` | Updated canonical shared Automatic Fallback contract. |
| `DATABASE_ARCHITECTURE.md` | Updated `ai_tasks.model_routing` and occurrence execution documentation to the canonical toggle-only route, legacy-list ignore/strip behavior, and updated evidence fields; explicitly notes no migration needed. |
| `tests/test_automatic_fallback_contract.py` | New regression suite covering the full UX/runtime contract, Update Bio parity, legacy safety, dynamic pool, exclusions, and disabled behavior. |
| `tests/test_taskloom_model_routing.py` | Updated to primary + toggle contract, legacy stripping/ignoring, no fallback management UI, and shared-pool runtime behavior. |
| `tests/test_task_routing_shared_fallback.py` | Updated ordering to primary then shared pool; legacy explicit lists ignored; global-off gate primary-only; evidence no longer lists configured fallbacks. |
| `tests/test_task_routing_reliability.py` | Updated stored legacy route, disabled fallback, request-failure, and metadata tests to shared-pool/legacy-ignore semantics. |
| `tests/test_task_routing_snapshot.py` | Updated snapshot normalization/storage tests to canonical toggle-only route; legacy configured fallback is ignored and shared candidate used only when eligible. |
| `tests/test_automatic_model_fallback.py` | Updated manual route helpers and assertions; legacy lists ignored in both global-off and global-on cases; dynamic pool updated route unchanged. |
| `tests/test_task_model_routing.py` | Updated manual routing fallback-progression test to use the dynamic shared pool instead of an embedded fallback list. |
| `IMPLEMENTATION_REPORT.md`, `INVESTIGATION.md` | Final implementation/investigation reports. |

No SQL, schema migration, secret, Render setting, deployment, second executor,
second scheduler, or second router was added.

## 3. Regression coverage added

`tests/test_automatic_fallback_contract.py` proves:

1. **Creation flow**: mode/provider/model pages never request or render
   fallback-model selectors, lists, scope, order or management buttons; only
   primary selection and the Automatic Fallback toggle exist; legacy
   `model_scope`/`fb_*` callbacks are refused; stored routing is canonical.
2. **Update Bio flow**: creation and editing show exactly the same toggle-only
   contract; saving on/off persists only the toggle; review label is
   `Automatic Fallback: On/Off`.
3. **Legacy stored lists**: legacy fields are stripped by
   `TaskCandidate`/creation/update/execution normalization and hidden from the
   editor; unchanged updates preserve canonical primary/toggle; arbitrarily
   long/invalid legacy entries are ignored without validation.
4. **Dynamic pool**: Model Testing `AVAILABLE` candidates are used automatically;
   untested/failed/cached entries never enter the pool; a newly eligible model
   serves the next execution without editing the stored Task route or dict.
5. **Exclusions**: primary duplicates, failed/unavailable models, disabled or
   uncredentialed/unhealthy providers, cooling/quarantined providers and
   models, tool-incompatible models and non-tool-capable providers are skipped
   with precise reasons; only the eligible tested model serves.
6. **Disabled fallback**: task toggle off or global switch off attempts the
   primary only and never switches models.
7. **Update Bio runtime**: the stored toggle-only route drives the shared pool
   when on and primary-only behavior when switched off.

Existing focused suites were updated to the same contract and remain green.

## 4. Validation

| Check | Result |
|---|---|
| Focused contract/routing/wizard/editor/ui suites | **222 passed** |
| Full suite `PYTHONPATH=/tmp/pydeps2:. python3 -m pytest -q` | **8,585 passed, 27 skipped** (231.34s) |
| `python3 -m compileall -q backend tests` | exit 0 |
| `git diff --check` | exit 0 |

No live Telegram/Render execution, production Task #22 run, live Model Testing
discovery, or provider/model behavior is claimed. Tests use scripted providers
and in-memory repositories; Telegram UX is verified at handler/render level.

## 5. Known limits and preserved examples

- **No live Telegram UI session.** Handler/render tests verify buttons and
  callback data, not Telegram client rendering.
- **Production Model Testing pool not inspected.** Dynamic pool tests exercise
  the existing runtime candidate-feed path, not live discovery traffic.
- **No production provider call or deployment.** No secrets or Render settings
  changed.
- **Legacy rows are not migrated.** Old stored fallback fields may remain in
  the database until a validated write; all application reads/runtime ignore
  them safely.

This latency reference example is preserved because
`tests/test_ai_latency_instrumentation.py` parses it from this report:

## 6. Follow-up: task editor stale version, fallback persistence, catalog cache

Inspected baseline: `origin/main` `9216a8900453e800e1dbf8b0c67d26637b686756`.

### Confirmed root causes and implemented fixes

1. **Task editor stale-version saves**
   - Confirmed: `ai_tasks.version` is the shared CAS token and runtime
     bookkeeping (the scheduler's `advance_next_run` writing `next_run_at`)
     increments it. An open edit form therefore failed stale even when the
     task DEFINITION had not changed; a genuine concurrent definition edit
     correctly failed stale, and Reload rebuilt the editor from the current
     task version.
   - Fix: `TaskDraft` now records a canonical `editing_base` fingerprint of the
     editable definition when the editor opens (`definition_fingerprint`). On a
     CAS miss in `_wizard_create`, the task is re-read: only when the stored
     definition still exactly matches the opened base (runtime-only version
     bump) does the handler rebase to the current version and retry the same
     CAS `update_definition`. Any real definition change still returns the
     stale notice and writes nothing; explicit Reload still re-prefills from the
     current stored task and adopts its version.
2. **Automatic Fallback persistence**
   - Confirmed: the toggle-only route `{mode, provider, model, fallback}` was
     already used by the wizard and in-memory repository, but the Supabase
     update path serialized the RAW incoming `model_routing` map after only
     validating the merged copy. Legacy list/scope fields in an update could
     therefore be persisted instead of the canonical primary + toggle. The
     global Model Fallback panel also read the in-memory cache without first
     loading the durable settings document.
   - Fix: Supabase `update_task` now writes the normalized
     `merged["model_routing"]`, so the canonical fallback boolean persists and
     legacy fields are stripped. The Model Fallback panel/toggle uses
     `fallback_settings.ensure_loaded()` so the persisted setting is shown and
     toggled only after the durable document is loaded. No schema change or
     new column was added; the existing `ai_tasks.model_routing` JSON format
     carries the contract.
3. **Model catalog cache**
   - Confirmed: Taskloom kept a second process cache (`_MODEL_CATALOGS`) that
     could stay stale after the shared `model_discovery` cache was refreshed by
     Model Testing or another caller. Separately, opening Test Modules always
     called `test_snapshot.load_snapshot()` even when the authoritative
     in-memory `_last_test_payload` already held the latest results.
   - Fix: removed `_MODEL_CATALOGS` from Taskloom. `_model_choices` reads the
     shared `model_discovery` cache through `catalog_models`; status reads the
     same cache's recorded fetch status/source; `reset_model_catalog_cache`
     clears the shared cache. `_ai_test_models_action` returns the in-memory
     `_last_test_payload` when it has results and only reads the durable
     snapshot on a cold process. No additional polling, cache, or registry was
     added.

### Regression coverage and validation

- New `tests/test_editor_fallback_catalog_regressions.py` covers: runtime-only
  version advance saving without stale while preserving edits; real concurrent
  definition change still failing stale and Reload adopting current version;
  fallback ON surviving save, reopen and later updates; Supabase persistence of
  the canonical toggle and legacy-field stripping; selector visibility of
  shared-cache refreshes without a second cache; and Test Modules reopening
  from the in-memory payload with no DB snapshot read while showing newly
  eligible models after refresh.
- Existing ON/OFF runtime behavior remains covered by
  `tests/test_automatic_fallback_contract.py` and
  `tests/test_automatic_model_fallback.py`.
- Focused suites: 186 passed (task editor, routing, contract, selector catalog,
  model tester snapshot/grid, repository, automatic fallback).
- Broader suite (`PYTHONPATH=/tmp/pydeps:. python3 -m pytest -q`): 8,586
  passed, 27 skipped; 5 failures only in `tests/test_egress_attribution.py`
  caused by the test environment resolving httpx 0.29.0 instead of the pinned
  httpx 0.27.0. Re-running that file with httpx 0.27.0 installed in an isolated
  path: **55 passed**.
- `python3 -m compileall -q backend tests`: exit 0.
- `git diff --check`: exit 0.

```
AI_LATENCY_TRACE id=9f3a1c7d2e40 outcome=success total_ms=1619.8 stage_count=11 dropped=0 skipped=0 provider=gemini model=gemini-2.5-flash provider_calls=2 provider_retries=0 tool_calls=0 db_calls=6 db_ms=48.2 stages=telegram_update:1.8:ok,semaphore_wait:0.3:ok,config_load:12.4:ok,telegram_context:41.6:ok(messages=10),ai_history_restore:26.7:ok(depth=1,count=50),context_build:1.2:ok(depth=1),prompt_build:8.9:ok(depth=1),provider_request:1498.3:ok(depth=1,attempt=1,call=primary),conversation_update:0.6:ok(depth=1),ai_engine:1536.9:ok,telegram_delivery:26.8:ok(chunks=1)
```
