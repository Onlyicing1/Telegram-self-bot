# Investigation and Implementation: Final Automatic Fallback UX and Runtime

Date: 2026-12-17

Repository: `Onlyicing1/Telegram-self-bot`

Inspected baseline: `origin/main` at
`b058e10c1bd9151173006b21540c903280209fd9`.

## A. Findings before the change

Every layer still exposed or depended on user-selected fallback models:

1. **Schema/validation/serialization**
   - `backend/ai/task_model_routing.py` canonical manual routing included
     `fallback_scope` and `fallbacks`, validated each fallback entry against the
     provider catalog, enforced scope, bounds, deduplication and ordering, and
     returned the list from `normalize_routing` / `routing_pairs`.
   - `TaskDraft` stored `fallback_scope`, `fallback_entries` and
     `fallback_pick_provider`; `draft_routing` serialized them and
     `draft_from_task` prefilled them into the editor.
   - Wizard review showed a fallback list; evidence emitted
     `configured_fallbacks` and `fallback_scope`.
2. **Telegram UI**
   - `backend/bot/handlers/taskloom.py` rendered fallback order/entries, scope
     toggle, add/remove/up/down controls and dedicated fallback provider/model
     pages. The same wizard is shared by Task creation, Task editing and Update
     Bio, so all three exposed fallback-model management.
3. **Runtime**
   - `ProviderManager` tried configured fallback lists from routing (regardless
     of task scope) before appending shared Model Testing candidates, and could
     run a legacy explicit fallback even when the global Automatic Fallback
     switch was off. The task toggle and global switch interaction was
     inconsistent with the final disabled-primary-only rule.
4. **Legacy storage**
   - Old rows could contain `fallback_scope`/`fallbacks`; the canonical
     validator required them to remain in normalized output, so they could
     re-enter drafts, API responses and routing evidence.

## B. Implemented contract

### UX (creation, editing, Update Bio)

- Only primary model selection (auto/manual provider/model) and the Automatic
  Fallback on/off toggle remain. No fallback-model list, selector, scope,
  ordering, add/remove control, extra question or management callback is
  rendered.
- Legacy `model_scope` / `fb_*` callbacks and legacy fallback wizard steps are
  refused or mapped to the single model page without exposing a selector.
- Review shows `Automatic Fallback: On/Off`; the editor round-trips only the
  primary and toggle.

### Schema/validation/serialization

- Canonical manual route is
  `{mode:'manual', provider, model, fallback:<boolean>}`.
- `normalize_routing` accepts legacy `fallback_scope`/`fallbacks` keys for
  old-row compatibility but ignores them completely (no catalog validation,
  bounds or scope checks) and returns only the canonical fields.
- `routing_pairs` returns only the primary pair.
- `TaskDraft`, `draft_routing`, `build_candidate`, `TaskCandidate`,
  `TaskCreationService`, `TaskManagementService.update_definition`,
  `TaskRepository` validation and execution routing all share this canonical
  normalization.
- Unchanged-task updates that omit `model_routing` keep the stored primary and
  toggle; updates carrying legacy fields normalize them away. No DB migration
  was added.

### Runtime

- `ProviderManager.chat` still owns the single routing/retry/health path.
- Primary model is always first.
- Automatic Fallback active only when the task toggle is on **and** the global
  Automatic Fallback switch is on. Otherwise a manual route is primary-only.
- When active, the manager dynamically discovers eligible `AVAILABLE` Model
  Testing candidates from `_automatic_fallback_pairs`:
  - priority provider first, deterministic order;
  - deduplicated and primary-excluded;
  - bounded by the existing `_MAX_SHARED_ROUTING_CANDIDATES = 3` limit;
  - excludes disabled/missing-credential/unhealthy providers, cooling or
    quarantined providers/models, unavailable/404/tool-incompatible models,
    unsupported capabilities, and already-attempted pairs;
  - pool updates apply to the next execution with no Task edit.
- Legacy `fallback_scope`/`fallbacks` are never consulted and cannot restrict
  or extend the pool.
- Retry, cooldown, quarantine, provider eligibility, capability checks,
  prepare-ahead evidence and failure diagnostics are preserved. Evidence no
  longer emits `configured_fallbacks`/`fallback_scope`; it records configured
  primary, actual pair, task/global fallback flags, fallback occurrence/reason
  and bounded attempts.
- Auto routing (`model_routing={}`) remains governed by the global Automatic
  Fallback switch.

## C. Regression coverage

- New `tests/test_automatic_fallback_contract.py` covers creation, editing and
  Update Bio toggle-only UX; legacy callback refusal; legacy stored-list
  stripping in creation/update/execution/draft; dynamic Model Testing pool
  without Task edits; primary/duplicate/failed/unavailable/quarantined/
  incompatible exclusions; disabled task/global fallback primary-only; and
  Update Bio runtime parity.
- Updated `test_taskloom_model_routing.py`,
  `test_task_routing_shared_fallback.py`, `test_task_routing_reliability.py`,
  `test_task_routing_snapshot.py`, `test_automatic_model_fallback.py`, and
  `test_task_model_routing.py` to the canonical contract.
- Existing wizard/editor/UI/manager suites remain green.

## D. Validation results

- Focused contract/routing/wizard/editor/ui suites: **222 passed**.
- Full suite `PYTHONPATH=/tmp/pydeps2:. python3 -m pytest -q`: **8,585 passed,
  27 skipped** (231.34s).
- `python3 -m compileall -q backend tests`: exit 0.
- `git diff --check`: exit 0.

## E. Limits / unverified behavior

- No live Telegram UI session, production provider call, live Model Testing
  discovery, Task #22 execution, or Render deployment was run.
- Tests use scripted providers and in-memory repositories; handler/render
  behavior is verified, not the Telegram client visual rendering.
- Old database rows are not backfilled or migrated; legacy fields remain safe
  because all application read/runtime paths ignore them and validated writes
  strip them.
- No Supabase SQL/schema, secret, Render configuration, scheduler, executor,
  ToolRegistry, or ToolExecutor authority change was made.
