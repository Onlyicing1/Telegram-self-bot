# Implementation Report — Taskloom Telegram selector loads the complete Gemini catalog

**Date:** 2026-12-09

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), `main`

**Starting HEAD:** `2a0a4c760da5999e89bd0c365a38b322b9fb27a6`
(the previous catalog/fallback delivery, confirmed live by the owner)

**Fix commit:** `bdd347037ab4c37774fa4fc847f0adbe3b4e1ad8`
(`fix: load the complete model catalog in the Taskloom selector`)

**Status:** implemented and validated offline. **The live Telegram panel was
not viewed after deployment, and no live provider call was made.** The final
acceptance check remains: open Task #22 → Edit → Model → Gemini after this
commit is live and confirm the page shows the discovered catalog, not only the
two offline models.

---

## 1. The actual selector path and the root cause

The Telegram path was completely separate from the catalog endpoints fixed in
`2a0a4c7`:

```
Task → Edit → Model routing (action:taskloom_wizard:step:model)
  → taskloom._render_model_step
    → taskloom._model_choices(provider)
      → task_model_routing.catalog_models(provider)
        → model_discovery.get_cached_models(provider)
          or model_discovery.fallback_models(provider)
      → [:MAX_MODEL_CHOICES]        # 8
```

`_model_choices` never called `fetch_models`. It could only read the
process-local discovery cache, or the curated offline list when that cache was
empty. The cache is populated only when another surface calls `fetch_models`:
the catalog endpoints, the Model Tester's run, or the AI provider model panel.
Opening the Taskloom editor runs none of them, and provider catalog requests are
optional traffic (OFF by default). On the live Render process the cache was
therefore empty for this path.

The curated offline list for Gemini is exactly:

```
_FALLBACK_CATALOG["gemini"] = ["gemini-2.5-flash", "gemini-2.5-pro"]
```

That is precisely the two-button list in the screenshot. The selector was
silently presenting the offline degradation list as if it were the complete
catalog. The `models[:30]` fix in `2a0a4c7` changed the HTTP endpoint, not
this path. Even with a populated cache, `[:MAX_MODEL_CHOICES]` would still have
hidden every model after the eighth.

There was no provider/capability exception and no pagination failure on this
path: discovery simply never ran.

## 2. Implementation

### 2.1 One authoritative discovery call

`backend/ai/task_model_routing.py` adds
`discover_catalog_models(provider, *, refresh=False)`. It wraps the EXISTING
`model_discovery.fetch_models` — the same call the Model Tester and the catalog
endpoints use — with `get_api_key_for_provider` / `get_base_url_for_provider`.
It adds no second discovery implementation.

- Returns `(ids, state)` with `status` (`ok`, `empty`, `error`, `incomplete`,
  `no_key`, `unknown_provider`), `source` and `count`.
- `ok` means the complete live catalog. A partial paginated set is discarded
  by discovery and reported `incomplete`; the curated list is returned with
  that state, never as a complete catalog.
- `no_key` is distinct from a failed request.
- Ids pass the same chat-capability filter and deterministic sort as
  `catalog_models`, so the buttons and the routing validation use one set.
  A discovered 3.x model now passes `valid_pair` because the same
  `fetch_models` result is in the process cache.

### 2.2 The Telegram callback path

`backend/bot/handlers/taskloom.py`:

- `_ensure_model_catalog(provider, refresh=False)` loads the complete list
  before a model page is rendered. A complete result is reused for five
  minutes; a failed/partial one retries after 30 seconds; `refresh=True` forces
  a new provider request. A newer complete result replaces the old snapshot.
- `_wizard_action` runs the discovery for the selected provider on the real
  callback that opens the model page (`set:model_provider`,
  `set:fb_provider`, `step:model_name`, `step:model_fb_name`). It first edits
  the same panel to `Loading the <provider> model catalog…`; failures are
  swallowed so the panel still renders.
- A new `refresh_models` action edits the panel to `Refreshing the <provider>
  model catalog…`, calls discovery with `force_refresh`, and re-renders with an
  honest result notice. This is the retry path after a failure or incomplete
  result.
- The model page renders the COMPLETE list in pages of `MAX_MODEL_CHOICES`
  (8), with `N models · page x/y`, Previous/More model rows and a permanent
  Refresh row. Button callbacks carry the ABSOLUTE index into the full list,
  so pagination is not truncation and a selection resolves to the exact
  catalog entry. `model_page` is UI-only draft state and is never persisted.
- A non-OK discovery is shown as a state line: no API key, incomplete
  (partial result discarded), error, or empty. The offline list is never
  labelled complete. A failed discovery still allows the curated models to be
  selected, but the page says they are offline.
- Provider pages no longer reject a provider whose catalog is empty before
  the model page opens. The owner reaches the empty/error state and the
  Refresh button instead of a dead-end notice.

`backend/ai/task_wizard.py` adds the UI-only `model_page` field to `TaskDraft`.
No routing, fallback, persistence or candidate contract changed.

`ProviderManager`, the scheduler, the executor, the database, Supabase,
`DATABASE_ARCHITECTURE.md` and Render configuration are untouched. Auto mode,
manual primary selection, fallback scope/order and edit/reopen behavior are
unchanged.

## 3. Tests

New `tests/test_taskloom_model_selector_catalog.py` — **6 tests**, driving the
real Telegram wizard callback and rendering path (`_wizard_action` →
rendered buttons), with the real `fetch_models` pagination over a fake HTTP
boundary:

1. Three Gemini pages with 40 eligible 2.x/3.x models: every model appears
   across the pages; page count and total are rendered; image, embedding and
   non-`generateContent` models are excluded; the displayed set equals the
   validated catalog.
2. The second page fails: status is `incomplete`, the partial page is
   discarded, the page states this, and only the two curated offline models
   are shown.
3. A failed discovery is recovered by Refresh: the loading edit is sent, a
   newer successful result replaces the offline list, and status becomes `ok`.
4. A stale complete snapshot is replaced by a newer successful discovery
   (no old model remains selectable).
5. Selecting a 3.x model from a later page stores the exact
   `(gemini, gemini-3-pro-preview)` pair and produces a valid routing payload.
6. The selector and the router validate the same complete model set.

Existing routing and editor tests still pass, including the edit → save →
reopen cycle (`test_edit_round_trip_preserves_every_model_setting`) and all
Taskloom UI suites.

Results (Python 3.12 virtualenv, repository requirements installed):

```
pytest tests/test_taskloom_model_selector_catalog.py          -> 6 passed
pytest <selector + routing + edit round trip suites>          -> 45 passed
pytest <other Taskloom suites>                                -> 123 passed
pytest -q   # full suite
    -> 8,378 passed, 27 skipped, 6 failed (186.08 s)
python -m compileall -q backend                               -> exit 0
git diff --check                                              -> clean
```

Five failures are the same pre-existing failures recorded by the previous
delivery (migration/doc inventory, documented private-message counts,
month-rollover fixture, six-hour bandwidth bound). The sixth,
`test_history_ai_tools.py::test_map_calls_are_paced_instead_of_fired_as_one_burst`,
is a timing test that passed twice when rerun alone; it is unrelated to this
change and flaky under full-suite load.

## 4. Delivery and remote verification

- Fix commit: `bdd347037ab4c37774fa4fc847f0adbe3b4e1ad8`.
- Base: `2a0a4c760da5999e89bd0c365a38b322b9fb27a6`.
- Push: `2a0a4c7..bdd3470  HEAD -> main` (no force push, no rebase, no
  history rewrite).
- `git fetch` + `git rev-parse origin/main` + `git ls-remote origin
  refs/heads/main` all report `bdd347037ab4c37774fa4fc847f0adbe3b4e1ad8`.
- `git merge-base --is-ancestor origin/main HEAD` exited 0; the fix commit is
  an ancestor of the remote branch.
- `git status --porcelain` was empty after the code push.
- This documentation commit only records the delivery; a commit cannot contain
  its own SHA. It changes no code.

## 5. Limitations and acceptance

- **No live verification.** The tests prove the real Telegram callback and
  render path with a fake HTTP boundary. They do not prove the live Telegram
  client rendered the panel, and no live Gemini request was made. The owner
  must confirm the panel after this commit is deployed.
- The live panel will page through the catalog (8 models per page) instead of
  showing every model on one screen. This is a Telegram keyboard bound, not a
  truncation: the total count, Previous/More rows and absolute-index selection
  keep every eligible model reachable. Use **More models** to reach later
  3.x entries when the provider returns more than one page.
- The catalog still relies on the provider's own listing, the
  `generateContent` method and the existing chat-family filter. There is no
  separate "retired" flag in the API; a model the provider stops listing is
  not shown.
- When discovery fails, the curated offline list is shown with an explicit
  state; it is not a live-availability claim. The Refresh row retries.

---

# Appendix A — Previous delivery report (complete provider catalogs and fallback)

**Date:** 2026-12-09

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), `main`

**Starting HEAD:** `06cb713df188d414ef87102d0b524bb48d7ad362`

**Fix commit:** `f66dc101c88f7d93a42b378ee2bfeddb8431a182`
(`fix: complete model catalogs and stop repeating fallback candidates`)

**Upstream merged:** `1f9c31428140661189690eb40db95bdf0bd4ba43`
(`45d5451` per-task model routing + its delivery docs)

**Delivered merge HEAD:** `7af3fd365a37f38bfe5e658e433b77d6e7997446`
(`merge: reconcile model routing with upstream per-task routing`)

**Status:** implemented and validated offline. **No live provider calls were
made**, so live Gemini/OpenAI availability and pagination are not claimed as
verified. No SQL was executed, no Supabase data was modified, and no Render
configuration, environment variable or deployment was changed.

---

## 1. Root cause — incomplete provider model catalogs

Two independent truncations existed on the catalog path:

1. **A fixed display slice in the catalog endpoints.** `backend/web/app.py`
   built each provider's model list as `models[:30]`. Gemini model ids are
   sorted alphabetically, so `gemini-2.5-*` ids filled the slice and every
   `gemini-3-*` id after the thirtieth was silently dropped. The selector
   therefore showed only the 2/2.5 generation even when discovery had returned
   the full list. This was a display cap, not a provider limitation.
2. **A partial paginated catalog could be published as complete.** Gemini
   discovery follows `nextPageToken`, but pages read before a later-page
   failure were treated like a complete catalog (source `api`), so callers
   could not distinguish a truncated page set from the provider's full list.
   The Model Tester and the Taskloom/per-task selector consume the same
   discovery catalog, so the truncation reached every selector.

The same authoritative catalog feeds both paths: Model Tester publishes its
proven candidates through `ProviderManager.set_model_candidates`, and per-task
routing validates against `catalog_models()` (cached discovery, else the
curated offline catalog). No second catalog exists.

## 2. Implementation — complete catalogs

`backend/ai/model_discovery.py`:

- Added structured fetch outcomes: `ok`, `empty`, `error`, `incomplete`
  (`_DISCOVERY_*`), readable through `get_last_fetch_status()`.
- Gemini pagination follows `nextPageToken` until it is absent, bounded to
  `_MAX_DISCOVERY_PAGES = 10`. A failed later page returns `incomplete`; a
  token still present after ten pages also returns `incomplete`.
- A partial page set is discarded, never cached or published as the live
  catalog. The curated offline list is served instead, and the status records
  which state produced it.
- The cache stores the status (`_remember_cached` re-states it), and
  `clear_cache` / `reset_fetch_source` clear the status with the source.
- Existing chat-capability filtering is unchanged: embeddings, image and
  other non-chat families (`supportedGenerationMethods`, model-id rules) stay
  out of the selector. Retired/unsupported ids are not invented or substituted.

`backend/web/app.py`:

- Removed the `models[:30]` cap from `/api/ai/models` and
  `/api/ai/models/{provider}`; both return the complete discovered list.
- Both responses now carry `source` (`api` / `fallback`) and
  `discovery_status` (`ok` / `empty` / `error` / `incomplete` / `unknown`),
  so a live, empty, failed and partial discovery are distinguishable.
- Existing provider/model validation and the response shape otherwise stay
  the same.

Taskloom model selection and per-task routing read the same catalog and keep
their existing validation: a model is offered only when it is a real,
chat-capable catalog pair, and an unavailable pair fails honestly rather than
silently switching to a different model.

## 3. Root cause — repeated fallback candidates

`TaskExecutionCoordinator._prepare_calls` allows up to
`MAX_PREPARATION_ATTEMPTS` (3) regeneration rounds. Every round called
`ProviderManager.chat()` from scratch. The manager rebuilt its candidate pool
each time and had no knowledge of the pairs earlier rounds had used, so the
configured primary was selected again after it had already failed. With one
fallback, the same primary could be asked in all three rounds of one
occurrence.

## 4. Implementation — execution-scoped fallback progression

`ProviderManager` remains the only routing/fallback authority.

- `chat()` accepts an optional execution-scoped `attempted_candidates` log
  (attempt dicts or `(provider, model)` pairs). `_normalize_exclusions()`
  reduces it to exact pairs; malformed entries and model-less entries are
  ignored.
- Excluded pairs are skipped in the auto pool with the recorded reason
  `attempted_in_this_execution`, and `_routing_eligible()` applies the same
  exclusion under per-task manual routing while preserving the configured
  order and same-provider/cross-provider scope.
- Metadata records `attempted_candidates` (provider, model, outcome,
  category), `configured_primary_provider/model`, `candidates_attempted` and
  `provider_matrix`. Exhaustion goes through the existing `_fallback()` path
  with the attempt details and the configured primary pair.
- Exclusion is per invocation chain only. It never blacklists a model
  globally; a new occurrence starts with an empty log and may use the
  configured primary again, subject to the existing health/cooldown rules.
- Fallback-off behavior is unchanged: the configured primary is the only
  candidate. Existing retry/cooldown/health and candidate limits are unchanged
  (`MAX_FALLBACKS = 4` for per-task routing; one immediate retry of the same
  model remains a retry, not a fallback).

`backend/ai/task_execution.py`:

- The occurrence owns one attempt log, shared across its bounded rounds and
  passed to every preparation call. `TaskPreparationError` carries
  `provider_attempts`; rejected content marks the serving pair
  (`empty_response`, `invalid_json`, `content_policy_rejected`) instead of
  leaving it recorded as a plain success.
- Success metadata persists `provider_attempts`; failure diagnostics include
  the same record, so attempt order and failure categories survive the
  terminal outcome.
- The upstream per-task routing contract is kept intact: `_prepare_calls`
  accepts both `attempted_candidates` and `routing`, returns
  `(prepared, routing_evidence)`, and the execution record persists both
  `model_routing` (configured/actual pair, fallback reason, attempts) and
  `provider_attempts`. Auto tasks send no routing at all; manual selection and
  persisted fallback configuration are unchanged.
- A stored routing that no longer validates still fails with
  `invalid_model_routing`; nothing is silently substituted.

No provider is constructed in task code, no second router/fallback loop was
added, and no scheduler, executor or unrelated AI architecture was changed.

## 5. Tests

New `tests/test_task_model_routing.py` — **15 tests**:

- Gemini pagination across three pages; every eligible model is present.
- Non-chat/image models are excluded; empty, error and incomplete discovery
  are reported as such and never presented as a live complete catalog.
- The web catalog returns all 40 discovered models (no display slice), and
  the Taskloom candidate pool receives the complete proven catalog.
- Through the real `ProviderManager` + `TaskExecutionCoordinator._prepare_calls`
  seam: primary failure → next untried candidate; consecutive failures advance
  through distinct pairs; exhaustion reports the exact order; fallback off
  tries only the primary; cross-provider order; new occurrence may reuse the
  primary; cooldown rules still apply; attempted-pair exclusion is reported.
- The merged per-task routing path: a failed configured primary is not asked
  again in the next regeneration round; the configured fallback succeeds and
  the routing evidence records configured vs actual and the attempt order.

Results (Python 3.12 virtualenv, repository requirements installed):

```
pytest tests/test_task_model_routing.py
    -> 15 passed
pytest tests/test_task_model_routing.py \
       tests/test_taskloom_model_routing.py \
       tests/test_taskloom_edit_round_trip.py
    -> 39 passed
pytest -q   # full suite on the merged tree
    -> 8,373 passed, 27 skipped, 5 failed (175.28 s)
python -m compileall -q backend
    -> exit 0
git diff --check
    -> clean
```

The five full-suite failures are the same failures recorded by the previous
delivery and are outside the model-discovery/routing paths:
`test_database_architecture_doc` (migration inventory vs the audit document),
`test_database_setup_order`, `test_private_message_db_security` (documented
counts), `test_outbound_bandwidth_policy` (month-rollover fixture) and
`test_render_bandwidth_sources_diagnostic` (six-hour bound).
`DATABASE_ARCHITECTURE.md` was deliberately not modified by this task.

New tests use a fake HTTP boundary for discovery and scripted real
`BaseProvider` instances for routing; no live provider was called.

## 6. Delivery and remote verification

- Fix commit: `f66dc101c88f7d93a42b378ee2bfeddb8431a182`.
- Upstream merged: `1f9c31428140661189690eb40db95bdf0bd4ba43`.
- Merge commit / code HEAD: `7af3fd365a37f38bfe5e658e433b77d6e7997446`.
- Push: `1f9c314..7af3fd3  HEAD -> main` (via the connected repository;
  no force push, no rebase, no history rewrite).
- `git ls-remote origin refs/heads/main` returned `7af3fd3...`; local
  `origin/main` after fetch was the same SHA.
- `git merge-base --is-ancestor origin/main HEAD` exited 0.
- `git status --porcelain` was empty after the code push; unrelated local
  work and stashes were left untouched.

This documentation commit only records the delivery; a commit cannot contain
its own SHA. It changes no code.

## 7. Remaining limitations

- **No live verification.** Catalog completeness, Gemini pagination and live
  model availability were not tested against the real provider APIs. The
  automated tests establish the code paths with a fake HTTP boundary.
- When discovery is unavailable, empty or incomplete, the curated offline
  catalog is served (with `source=fallback` and the matching
  `discovery_status`). That list is an honest degradation path, not proof of
  live availability, and it was not expanded with unverified ids.
- Per-task manual routing still requires the upstream migration
  `supabase/migrations/20261209000000_add_task_model_routing.sql`; it was not
  executed. Auto tasks, catalog discovery and fallback progression do not
  depend on it.
- Taskloom's inline model page reads the same cached/curated catalog; the
  network-level status is exposed by the catalog endpoints, not as a separate
  line on that page.

---

---

## Appendix B — Previous delivery report (as delivered at `1f9c314`)


> Kept for history. Its SHAs, scope and verification describe the per-task
> model routing delivery; this task's changes are described above.

### Previous report: Editable post-send behavior and per-task model routing

**Date:** 2026-12-09

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), `main`

**Starting HEAD:** `06cb713df188d414ef87102d0b524bb48d7ad362`
(`docs: record the verified Model Tester and Scheduler delivery SHAs`)

**Feature commit:** `45d54516cecc120120015693a3af3ef34f5e3611`
(`06cb713..45d5451` pushed to `origin/main`).

**Status:** implemented and validated offline. **No live Telegram, Render,
Supabase or provider verification was performed.** No SQL was executed, no
live database was modified, and no deployment was made.

This report replaces the previous contents. Earlier delivery reports remain in
Git history; their evidence is untouched.

---

## 1. Existing behavior and the root cause of the edit limitation

The message post-send choice (`Keep Message` / `Delete Instantly` /
`Delete After Delay` with a custom delay) was added by `ec5e390` (`feat: add
Taskloom post-send message behavior`). The stored definition is already
faithful:

- `Keep Message` stores ONE `send_message` action.
- The other two store `send_message` → `delete_message_by_id`, with
  `not_before_seconds` (2 s or the chosen minutes) and two exact `$ref`s to
  action 1's own recorded `message_id` and `chat_id`.
- `draft_from_task` already read both delete modes back into the draft.

The limitation was in the **editor UI**, not in persistence:

- The edit hub (`STEP_EDIT`) showed the saved value only as a text line and
  offered one row — "Edit content" — that happened to contain the three
  buttons one level down. Nothing in the hub named the after-send setting, so
  the setting was not exposed as an editable field of its own.
- No test proved the edit → save → reopen cycle for any of the three
  behaviors. The existing suite proved creation and the edit-hub text only.

**Fix:** the edit hub now shows the persisted value AND has its own
"After-send behavior" row that opens the page which owns the three buttons
(the same page creation uses). The page renders the same controls for
creation and editing, so the two flows cannot drift. Verified by a new
create → edit → switch → save → reopen test for all three behaviors, a
custom-delay change, and a switch back to deletion.

Execution semantics were not touched: the durable relative wait, the parking
on `retry_pending` + `retry_at`, the `$ref` targeting and the exact sent
message are the existing implementation (`task_wizard.py`, `task_contract.py`,
`task_execution.py`, `backend/ai/tools/delete.py`).

---

## 2. Per-task model selection — architecture and persistence

### 2.1 Contract (`backend/ai/task_model_routing.py`, new)

Two modes:

- **Auto** — the existing default routing. Stored as `{}` (or omitted), so an
  untouched task behaves exactly as before and no routing metadata is added.
- **Manual** — one exact primary `(provider, model)`, plus:
  - `fallback` on/off;
  - `fallback_scope`: `same_provider` or `cross_provider`;
  - an ordered `fallbacks` list (max 4), validated entry by entry.

Validation is catalog-backed, never hardcoded:

- Provider names come from the ONE supported-provider registry
  (`discovery._PROVIDERS`), chat-capable only (`dummy` and the web-search
  capability are excluded).
- Model ids come from the EXISTING authoritative catalog: the provider's
  cached discovery models, falling back to the curated offline catalog
  (`model_discovery.fallback_models`), filtered by `is_chat_capable`.
- An unknown provider or model is refused. Nothing is substituted.
- Same-provider scope refuses another provider's model. Fallback entries
  without `fallback` on are refused. Duplicates are removed. Over-long lists
  are refused.

### 2.2 Persistence

The routing is part of the task DEFINITION, beside `ai_instruction`:

- New column `ai_tasks.model_routing jsonb NOT NULL DEFAULT '{}'`
  (migration prepared, **not executed** — see §6).
- `TaskRecord.model_routing` carries it; `_task_from_row` reads it; the
  in-memory repository stores it identically.
- A task with auto routing writes NOTHING (`_task_payload` drops the empty
  value), so no existing write changes shape and the column is only referenced
  when a task actually names a model.
- If the column is missing, create/update fails with an honest `ValueError`
  naming the migration instead of degrading to memory or dropping the value.
- `TaskCandidate` accepts `model_routing`; `None` (key absent) means "the
  caller did not speak about routing", so the natural-language edit path
  never clears a stored preference. `{}` is an explicit "back to Auto".
- `TaskManagementService.update_definition` writes routing only when the
  candidate carries the key. The wizard always carries it, so switching to
  Auto clears it on the existing CAS path.
- Definition edits still never rewrite occurrence snapshots;
  `discard_unstarted_occurrences` and the version check are unchanged.

### 2.3 Routing execution — still only ProviderManager

`ProviderManager.chat()` accepts one OPTIONAL request preference (`routing`).
It is popped before any adapter sees the kwargs, so no provider can be
configured by task data.

- Auto sends no routing at all: the request is byte-for-byte the previous one.
- Manual replaces the candidate pool with the EXACT configured pairs, in
  order. Fallback off leaves only the primary. Same-provider scope keeps only
  that provider's entries. Nothing else from the mesh is eligible — no global
  default, no discovery candidate, no "best" provider.
- Existing retry/cooldown/health logic still owns each attempt; one immediate
  retry of the SAME model is a retry, not a fallback.
- A model that is not registered, unhealthy or cooling down is recorded as
  `skipped` and the NEXT CONFIGURED alternate is tried. If none is left, the
  request fails honestly.
- The response metadata gains a bounded, content-free `routing` record:
  configured pair, actual pair, fallback on/off, scope, whether a fallback
  happened, the reason (a failure CATEGORY, never a provider message), the
  configured fallback list and the attempt order/outcomes.

`TaskExecutionCoordinator` passes the task's routing through the existing
preparator seam (`AIActionPreparator.prepare`, `tools=[]`), and persists the
bounded record:

- occurrence-time preparation puts it in the terminal `result_metadata`;
- prepare-ahead writes it beside the prepared action and the boundary carries
  it into the terminal record;
- a structured `AI_TASK_ROUTING` log line names the same facts.
- A stored routing that no longer validates fails the occurrence with
  `invalid_model_routing` instead of silently using the default model.

No provider is constructed outside the existing factory/manager, no second
router exists, no scheduler/executor/update loop was added, and static
(deterministic) tasks send no routing at all.

---

## 3. Creation and editing match

Both flows render the SAME pages from the same draft:

| Setting | Creation | Editing |
|---|---|---|
| Auto / Manual | Model row in the content page | Model row in the edit hub |
| Provider | provider page | provider page |
| Exact primary model | model page (catalog list) | model page (catalog list) |
| Fallback On / Off | toggle | toggle |
| Fallback scope | toggle | toggle |
| Ordered fallbacks | add / up / down / remove | add / up / down / remove |
| Post-send behavior | three buttons | three buttons + a direct hub row |
| Custom delete delay | input | input |

The edit hub displays the PERSISTED routing (`Auto (default routing)` or
`provider/model · fallback on/off`), and the review screen derives its rows
from the actual candidate. Tests save, close and reopen the editor and assert
the same values return.

---

## 4. Files changed

New:

- `backend/ai/task_model_routing.py` — contract, catalog, validation, labels.
- `supabase/migrations/20261209000000_add_task_model_routing.sql` — prepared
  migration (not executed).
- `tests/test_taskloom_model_routing.py` — 22 tests.
- `tests/test_taskloom_edit_round_trip.py` — 2 tests.

Modified:

- `backend/ai/providers/manager/manager.py` — optional per-request routing,
  exact candidate pool, bounded routing evidence.
- `backend/ai/task_execution.py` — pass routing to preparation, persist the
  evidence, fail closed on invalid stored routing.
- `backend/ai/task_wizard.py` — routing fields, candidate payload, prefill,
  review rows, routing labels and validation.
- `backend/bot/handlers/taskloom.py` — model pages, callbacks, edit-hub rows
  (model + after-send), action-switch reset.
- `backend/ai/task_candidate.py` — accept and validate `model_routing`.
- `backend/ai/task_creation.py` — candidate field and payload.
- `backend/ai/task_management.py` — definition edit writes routing only when
  the candidate names it.
- `backend/ai/database/task_repository.py` — record field, validation, row
  mapping, payload omission for auto, missing-column error.

No Telegram-handler, scheduler, executor or unrelated AI path was changed for
model routing.

---

## 5. Verification

Commands (Python 3.12 virtualenv, repository requirements installed):

```
python -m pytest -q -p no:cacheprovider tests/test_taskloom_model_routing.py \
    tests/test_taskloom_edit_round_trip.py
python -m pytest -q -p no:cacheprovider <focused Taskloom/task/model suites>
python -m pytest -q -p no:cacheprovider            # full suite
python -m py_compile <changed .py files>
git diff --check
```

- New regression files: **24 passed**.
- Focused suites (post-send, wizard, editor UX, input UX, UI, milestone,
  selection, dynamic model fallback, model selection/UI, model tester, task
  request optimizations/efficiency): **316 passed**.
- Full suite on the delivered tree (`45d5451`, clean worktree):
  **8,358 passed, 27 skipped, 5 failed**. All five failures reproduce on the
  untouched base `06cb713` and are unrelated to this change:
  `test_database_architecture_doc` (new migration not yet in the audit table),
  `test_database_setup_order`, `test_private_message_db_security` (documented
  counts), `test_outbound_bandwidth_policy` (November rollover fixture) and
  `test_render_bandwidth_sources_diagnostic` (six-hour bound).
- `py_compile`: exit 0. `git diff --check`: exit 0.

New tests cover: auto default; manual catalog validation; same-provider scope;
fallback-off never switching; same-provider order; cross-provider order;
auto untouched; invalid routing failing safely; repository persist/clear;
edit → save → reopen preserving provider, model, fallback, scope and order;
routing never cleared by an edit that does not mention it; all three post-send
behaviors switched on an existing task; custom delay persisted; exact `$ref`
targeting; relative (never absolute) wait.

---

## 6. Required manual Supabase migration

`supabase/migrations/20261209000000_add_task_model_routing.sql` must be applied
by the owner; this delivery did NOT execute SQL and did NOT change
`DATABASE_ARCHITECTURE.md`.

It adds `ai_tasks.model_routing jsonb NOT NULL DEFAULT '{}'` with an object
CHECK, a column comment and a PostgREST schema reload. Existing rows keep `{}`
(auto), so nothing changes until an owner selects a manual model.

Without the migration, task creation/editing that uses Auto still works
exactly as before; selecting a manual model fails with a clear message that
names the migration.

---

## 7. Delivery

- Feature commit: `45d54516cecc120120015693a3af3ef34f5e3611`.
- Base: `06cb713df188d414ef87102d0b524bb48d7ad362` (the starting
  `origin/main`).
- Push: `06cb713..45d5451  HEAD -> main`; `origin/main` re-fetched at the same
  SHA with an empty diff against the delivered tree.
- The worktree used for the delivery was clean at `45d5451`; the chat's main
  working tree keeps its pre-existing unrelated changes untouched.
- This documentation commit only records the SHAs (a commit cannot contain its
  own SHA); it changes no code.

One known consequence of the mandatory migration: the three migration/doc
inventory tests stay red until the migration is applied and the audit table
in `DATABASE_ARCHITECTURE.md` is updated. That document was deliberately not
modified by this delivery.

Not live verified: Telegram rendering of the new panels, an actual provider
call using a manual task, Supabase storage of a manual routing (the column is
not applied), and Render deployment.
