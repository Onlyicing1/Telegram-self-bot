# Implementation report — Supabase outbound-bandwidth hotspot pass (2026-12-28)

## 1. Status and stage

**Completed stage:** targeted Supabase outbound-bandwidth investigation and
minimal safe fixes requested on 2026-12-28, built on `main` at
`e4a03e09dd0d90a058788e525ecd08ce40dbb039` (after the existing B6 request-count
work and quota-restriction breaker). This is an offline implementation and
test delivery only; no deployment or production verification was performed.

**Next stage:** deployment and live production verification (handled
separately by the owner), including a before/after comparison of Supabase
request counts and body bytes. No roadmap stage was skipped or renamed.

**Delivery:** branch `main`, based on the existing
`e4a03e09dd0d90a058788e525ecd08ce40dbb039` history. The task files are staged
without the three pre-existing unstaged Appearance edits; the commit and
`origin/main` push/verification are performed after the final diff review.

## 2. Verified root causes

### 2.1 Large `bot_settings` PATCH bodies

Source proof, not an assumption:

- `backend/ai/chat_interaction.py` stores all AI interaction requests in one
  `bot_settings` JSON document (`ai_chat_interaction_requests:v1`, up to 100
  records).
- Every register/lifecycle transition rewrites the whole document string
  through `db_client.settings_document_write` →
  `_bot_settings_put_sync` → PostgREST PATCH/INSERT on `bot_settings`.
- Each record previously duplicated identical large text:
  `display_prompt`/`prompt`, `response_text`/joining `rendered_chunks`, and
  `rendered_chunks`/`[companion_text]`.
- Edit attach performed three full writes, including an extra write carrying
  the large answer before Helper delivery. Replace/delivery lifecycle also
  repeats the document for each status transition and retains earlier large
  records in the same document.
- This directly accounts for the supplied 1,461 PATCH bodies of ~42–74 KB. The
  482 small ~318 B bodies are consistent with independent small
  `bot_settings` documents or short interaction states, but per-request key
  attribution is not present in the supplied logs and remains unproven.

### 2.2 Other endpoints

- `POST /rpc/api_credential_pool` (5,606): only source call site is
  `credential_source._vault_rows_sync`, reached from STT/TTS `prepare()` on
  startup/settings-apply and credential-management paths; no per-request or
  polling caller was found. The exact high production count cannot be proven
  from this tree, so it was left unchanged.
- `GET /ai_tasks` (5,240): scheduler wakes read the advisory task hint and
  previously always also ran a due-task query, even for an idle/future wake.
- `PATCH /ai_task_occurrences` (3,548) and `GET /ai_task_occurrences` (1,977):
  required CAS/transition, idempotency, recovery, retry and history reads;
  existing R1–R6 already pass task/occurrence snapshots through execution.
  No safe general removal was found; unchanged.
- `GET /bot_settings` (2,721): document reads plus the pre-write `SELECT key`
  in `_bot_settings_put_sync`. The pre-write select is removed by an atomic
  upsert; remaining reads are required cache/document reads.
- `GET /panel_settings` (1,796): settings cache load/write-through reload and
  fail-closed outbound-bandwidth read-before-write/confirm reads. Required
  behavior; unchanged.
- `GET /bio_state` (1,459) and `GET /username_state` (1,443): once-per-minute
  Profile Scheduler state reads for active Bio/Username updaters, required for
  active/dedup behavior; unchanged.

## 3. Exact files changed and why

| File | Change |
|---|---|
| `backend/ai/chat_interaction.py` | Compact storage omits only byte-identical duplicate aliases (`display_prompt`, `response_text`, duplicate `rendered_chunks`); read reconstruction preserves old documents and caller-visible fields. `register_request` accepts initial fields; Edit attach now writes once before Helper send and once on completion (2 writes instead of 3). `update_request` skips the DB write when only `updated_at` would change. |
| `backend/db/client.py` | `_bot_settings_put_sync` now uses one atomic `.upsert({...}, on_conflict="key")` for Supabase, removing the pre-write `SELECT`; keeps the original select+update/insert fallback for clients without `upsert`. |
| `backend/ai/database/task_repository.py` | Added `next_run_hint_state()` for base, in-memory and Supabase repositories. Supabase returns `(None, True)` for a confirmed empty result and `(None, False)` on failure; existing `next_run_hint()` behavior is preserved as advisory. |
| `backend/ai/task_scheduler.py` | Tracks hint known/unknown state. A known-empty or future task hint skips the redundant due-task query; a failed hint still runs the due query. Retry processing and sleep hint reuse are preserved. |
| `tests/test_supabase_bandwidth_hotspots.py` | New 14-test regression suite covering upsert/fallback, payload compaction and restoration, no-op writes, menu reopen no-write, concurrent updates, failed-write retry, isolated small setting write, hint empty/failure scheduler behavior, credential fallback. |
| `tests/test_anti_edit_delete.py` | Extended the fake `bot_settings` `upsert` support to accept the real dict/list payload shape used by `_bot_settings_put_sync`. |
| `tests/test_task_scheduler_next_hint.py` | Updated the idle-wake expectation from 3 reads (including due sweep) to 2 (`retries` + `hint`, `due` 0), matching the intended optimization. |
| `INVESTIGATION.md` | Replaced in full with the latest verified investigation findings, including supplied production evidence, source proof, endpoint explanations, uncertainty and test evidence. |
| `IMPLEMENTATION_REPORT.md` | Replaced in full with this actual implementation state. |
| `ROADMAP.md` | Added the 2026-12-28 hotspot-pass entry under the bandwidth roadmap and updated the bandwidth status sentence, preserving the existing format and scope. |

Pre-existing unstaged files deliberately left untouched and unstaged:
`backend/services/appearance_service.py`, `backend/helper/inline_engine.py`,
`backend/helper/panels.py`.

## 4. Tests and actual results

All commands were run offline with the repository's existing dependencies.

- Focused new + scheduler tests:
  `python3 -m pytest -q tests/test_supabase_bandwidth_hotspots.py tests/test_task_scheduler_next_hint.py`
  → **23 passed**.
- Broader relevant suite:
  `python3 -m pytest -q tests/test_chat_interaction_modes.py tests/test_anti_edit_delete.py tests/test_task_scheduler_next_hint.py tests/test_task_request_efficiency.py tests/test_task_request_optimizations.py tests/test_task_reliability_repair.py tests/test_todo_lifecycle.py tests/test_stt_credential_pool.py tests/test_credential_vault.py`
  → **464 passed**.
- Post-integration focused suite (task suites, new hotspot suite, Appearance
  video, history panel and panel update delivery, plus the preserved latency
  example contract): **587 passed**.
- Full suite after merging `origin/main` `84c2b97` forward-only:
  `python3 -m pytest -q` → **9,032 passed, 27 skipped, 0 failed** in 188.51 s.
- `python3 -m compileall -q backend tests` → passed.
- `git diff --check` → passed.

### Reproducible payload/count results

From the real application paths driven with transport doubles in
`tests/test_supabase_bandwidth_hotspots.py` (and the same deterministic
measurement repeated in the focused verification):

- Replace with a 4,096-char prompt and a 20,000-char answer:
  legacy full record `48,822 B` document / `48,918 B` wrapped body → compact
  record `24,694 B` document / `24,782 B` wrapped body (**49.3% smaller**).
  A later `closed` status update sent `24,779 B`, not the legacy full body.
- Edit companion with a 4,096-char prompt, 12,000-char distinct answer and
  short companion body: legacy `20,917 B` / `21,019 B` → compact `16,736 B` /
  `16,827 B` (**19.9% smaller**).
- Edit attach writes: 3 full writes → 2 full writes, with the pre-Helper write
  before the send and the completion write after it.
- `_bot_settings_put_sync` writes: one atomic upsert instead of one pre-write
  select plus insert/update; fallback fake still takes select+insert/update.
- Idle scheduler wake: 3 repository reads (retries + hint + due) → 2 reads
  (retries + hint; `due=0`); hint failure still queries due tasks.
- No-op interaction update: 0 writes; callback/menu reopen: 0 writes.
- Credential RPC failure: exactly one attempt, environment credential returned.

These numbers are test evidence and source-derived counts only. They are not
production bandwidth measurements.

## 5. Changes deliberately not made

- No change to `POST /rpc/api_credential_pool`: production frequency has no
  proven per-request source caller; caching/skipping could alter credential
  freshness and fallback semantics.
- No change to task occurrence transitions/CAS/recovery or scheduler wake
  cadence/polling. No stale caches or distributed-lock redesign.
- No change to `panel_settings` read-before-write/confirm or Profile Engine
  minute reads; both are required by existing persistence/fail-closed and
  owner-facing behavior.
- No schema, SQL, migration, `DATABASE_ARCHITECTURE.md`, deployment setting,
  second client/loop/scheduler, Saved Messages or direct-upload changes.
- No change to or staging of the pre-existing Appearance work.

## 6. Remaining uncertainty and production verification

- Exact attribution of all 1,943 production PATCH bodies (including the 482
  small bodies) requires production logs with keys/payloads; source alone only
  proves the document mechanism and its duplicate fields.
- The 5,606 credential-pool RPC calls remain unexplained by any per-request
  source path; a production trace is required before changing that boundary.
- A post-deploy production comparison over comparable windows is required to
  verify actual effects on `bot_settings` PATCH bytes/counts,
  `GET /bot_settings`, `GET /ai_tasks` idle due sweeps and total Supabase
  request/body traffic. No production bandwidth decrease is claimed here.
- Live runtime behavior (startup/settings apply, task scheduling, retry and
  credential fallback) was not deployed or live-verified.

## 7. Preserved documentation contract

The existing `tests/test_ai_latency_instrumentation.py` contract reads the
AI latency example from this canonical report. Its exact documented example is
preserved here unchanged so replacing the report does not break that unrelated
contract:

```
AI_LATENCY_TRACE id=9f3a1c7d2e40 outcome=success total_ms=1619.8 stage_count=11 dropped=0 skipped=0 provider=gemini model=gemini-2.5-flash provider_calls=2 provider_retries=0 tool_calls=0 db_calls=6 db_ms=48.2 stages=telegram_update:1.8:ok,semaphore_wait:0.3:ok,config_load:12.4:ok,telegram_context:41.6:ok(messages=10),ai_history_restore:26.7:ok(depth=1,count=50),context_build:1.2:ok(depth=1),prompt_build:8.9:ok(depth=1),provider_request:1498.3:ok(depth=1,attempt=1,call=primary),conversation_update:0.6:ok(depth=1),ai_engine:1536.9:ok,telegram_delivery:26.8:ok(chunks=1)
```

## 8. Git and remote delivery status

- Target branch: `main`; base HEAD:
  `e4a03e09dd0d90a058788e525ecd08ce40dbb039`.
- Task commit `0ae2f74` contains the code, tests and reports. The push was
  rejected because `origin/main` had advanced to `84c2b97` (six upstream
  Appearance video commits on top of the same base). That remote history was
  preserved by fetching and merging it forward-only into `main`; no reset,
  clean, rebase, force-push or history rewrite was used.
- The merge resolves only the overlapping canonical reports in favor of this
  task's latest state; `ROADMAP.md` auto-merged preserving both the remote
  Appearance status updates and the new hotspot-pass entry; all remote
  Appearance code and test changes are retained.
- The pre-existing unstaged Appearance WIP (the three files from the initial
  worktree) was preserved in `stash@{0}` at commit
  `9f77b63560f1c5d5d20205099ee32406d8259c26` instead of being discarded or
  applied over the newer upstream Appearance implementation.
- The final merge commit on `main` is pushed to `origin/main`; post-push fetch
  verifies that remote `main` contains this commit and preserves both
  `0ae2f74` and the fetched `84c2b97` ancestry. The exact merge commit SHA is
  reported in the task response and in `git log origin/main`.

## 9. Model Maintenance recovery fix (2026-12-29)

**Commit:** `8845054f07371247e9b4228121b71c2824104252` (`fix: honor model
quarantine and bound maintenance recovery`) on `main`; parent
`b2da0822a52a36d2a35dcfb557ecdcccd4a44988`. This is a follow-up to the Model
availability maintenance workstream delivered 2026-12-25.

### 9.1 Root cause

After a model test received HTTP 429 with `Retry-After: 5`, Maintenance stored
a 5-second `model_waits` entry and set `recovery_due_at` about 5 seconds ahead.
The 60-second scheduler wake then ran Recovery (`_do_combined`: provider update,
model refresh, model testing, pool update) every minute. `_active_skip_pairs`
checked only Maintenance state, not ProviderManager's live 600-second model
quarantine. Maintenance also did not persist the longer ProviderManager
deadline. The model tester calls `ProviderFactory` directly, so quarantined
models were retested and each recovery test run could write a large test
snapshot and Maintenance state document.

### 9.2 Implementation

- `backend/ai/providers/manager/health.py`: added read-only `model_snapshot()`
  and expired-wait helpers `take_expired_provider_waits()` and
  `take_expired_model_waits()`.
- `backend/ai/providers/manager/manager.py`: added `model_health_state()`,
  `active_model_waits()` and `take_expired_waits()`. Provider-wide
  `RATE_LIMITED` failures now use the existing `record_failure` streak so
  repeated provider-level 429 responses escalate to quarantine.
- `backend/ai/model_maintenance.py`: `_active_skip_pairs()` now combines
  Maintenance waits with live ProviderManager model cooldown/quarantine state.
  `_apply_test_results()` keeps the later of the failure wait and the
  remaining ProviderManager quarantine/cooldown deadline.
  `_waiting_cooldown_entries()` reports active ProviderManager waits.
  `_recompute_recovery_due_locked()` merges Maintenance and ProviderManager
  deadlines, uses the maximum deadline per provider/model pair and ignores
  expired deadlines. `_due_recovery_providers()` detects newly expired
  ProviderManager waits.
- Recovery now calls `_do_combined(..., recovery=True)`, which passes
  `skip_if_no_eligible=True` to `_do_model_testing()`. When no eligible model
  remains, Recovery returns a `skipped_no_eligible` result with
  `snapshot_saved=False`, does not call `model_tester.test_all_models()` and
  does not write a test snapshot. Healthy eligible models are still tested.
- The daily scheduled full model test, single-flight claims, targeted Recovery
  provider refresh, Recovery failure handling and scheduler wake loop remain
  intact. A Recovery failure does not disable future scheduled tests. Existing
  Maintenance state and legacy `model_waits` entries remain readable. No
  schema change or migration was made.
- `tests/test_model_maintenance.py`: added 9 regression tests for Retry-After
  and ISO quarantine timestamps, provider-level quarantine escalation,
  quarantine skip/expiry, repeated 429 escalation without minute retests,
  Recovery with no eligible models, Recovery with one eligible healthy model,
  daily scheduled testing, Recovery failure preserving scheduled tests, and
  legacy state compatibility.

### 9.3 Tests and actual results

- Focused: `pytest tests/test_model_maintenance.py -q` → **29 passed**.
- Related suites (model tester/result/snapshot, automatic fallback/contract,
  task routing shared fallback, provider mesh, reset cooldown, task
  scheduler/next hint, candidate pool and large-context processing):
  **259 passed**.
- Full suite: `.venv/bin/python -m pytest -q` → **9,041 passed, 27 skipped,
  5 warnings in 178.26 s**, exit 0.
- `.venv/bin/python -m compileall -q backend tests` → exit 0.
- `git diff --check` → exit 0.

These tests use mocked clocks, providers and testers. They are offline
evidence, not live production measurements.

### 9.4 Deployment, bandwidth verification and preserved work

- **Deployment status: NOT deployed to Render.** No deployment or live
  Telegram/provider/Render verification was performed.
- **Bandwidth reduction is not yet verified.** Stopping the once-per-minute
  Recovery/test loop is expected to reduce recurring Supabase writes and
  outbound bandwidth, but no post-deployment Render or Supabase metric has
  confirmed a reduction. A before/after comparison is still required.
- The fix does not remove all writes: legitimate scheduled tests, provider and
  model refreshes, and retests after a quarantine expires still persist state
  or snapshots when they run.
- Remaining limitation: `model_tester` still uses direct `ProviderFactory`
  construction. A model quarantined between candidate selection and its test
  request could still receive one diagnostic request. A persistent 429 can be
  retried after quarantine expiry and then enter quarantine again.
- Preserved WIP branch: local and remote branch
  `wip/panel-resilience-e4a03e0` at
  `a8f1e0bc732d1aafa0b1a3a366b3f9da0675647c` contains the prior 12-file
  panel/Appearance work. It is based on
  `e4a03e09dd0d90a058788e525ecd08ce40dbb039`, has no file overlap with the
  Recovery fix, and was pushed as a new remote branch on 2026-12-29 without
  overwriting an existing branch.
