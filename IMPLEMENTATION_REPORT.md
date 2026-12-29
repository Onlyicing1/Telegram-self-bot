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

## 10. Outbound-write minimization follow-up (2026-12-29)

### 10.1 Base and synchronization

- Actual base commit: `f26ef63fa9e617778814b5f2997c0984cabf2ae8` (`origin/main`
  after fetch on 2026-12-29). Local `main` was at `45a4d145...`, 15 commits
  behind `origin/main`; it was fast-forwarded only to `f26ef63` (the 9 upstream
  commits, including `0ae2f74` Supabase hotspot fixes and `8845054` maintenance
  recovery fixes). No merge, rebase, reset or force-push was used.
- `origin/main` already contains `0ae2f74` (compact AI interaction documents,
  no-op interaction update, one-write Edit attach, atomic `bot_settings`
  upsert). Those upstream fixes were kept unchanged; the overlapping local
  `chat_interaction.py` changes were superseded by the upstream version, while
  `db/client.py` combines the upstream atomic upsert with no-op detection.
- `backend/services/appearance_media_refs.py` investigation: before this sync,
  the worktree matched `HEAD` `45a4d14` blob `7e6ff1dc...` (382-line v1) and
  `git diff` was empty. A prior restoration had replaced the user's snapshot
  version `fdce82b757...` (319-line v2 direct Helper `messages.uploadMedia`
  flow) with that `HEAD` version. That change is recoverable from Freebuff
  snapshot tree `a368cd70f7503dca173d5bb8cb554a6e0323dae8` (and the three
  pre-existing untracked test files match that snapshot's hashes and remain
  untouched). Latest `origin/main` deliberately removes
  `appearance_media_refs.py` in merge `971df53` in favor of public HTTP inline
  video delivery, so the recovered version was not restored over upstream; a
  local recovery copy is at `/tmp/outbound-backup/appearance_media_refs.recovered.py`.

### 10.2 Changes

- `backend/db/client.py`: keeps the upstream `.upsert(..., on_conflict="key")`
  path (one PATCH, no pre-write SELECT for unknown/changed values) and adds
  known-value tracking seeded by `bot_settings` reads and successful writes, so
  an unchanged known value returns `True` with zero requests. Fallback clients
  without `upsert` compare the stored value and skip identical writes. Failed
  writes clear the cached value; the in-memory fallback skips unchanged writes.
  Legacy AED shard saves skip unchanged shard documents in both DB and fallback.
- `backend/services/anti_edit_delete_service.py`: replaces contiguous shard
  splitting with deterministic SHA-1 id-hash assignment plus capacity overflow.
  The four existing shard keys and JSON-array document format are unchanged.
  Reads still combine all shards, filter by owner, sort by `captured_at`
  descending and cap at `MAX_ARCHIVE_ROWS`; legacy contiguous shards remain
  fully readable.
- `backend/ai/model_maintenance.py`: semantic state signature (ignores
  `updated_at`) skips identical persistence; `update_job` reports a change only
  when enabled/schedule actually differs; a valid loaded document seeds the
  persisted signature. Upstream quarantine/recovery behavior is preserved and
  a failed write rolls back.
- `backend/ai/test_snapshot.py`: deduplicates semantically identical snapshots
  (ignoring `created_at`) per writer identity; a failed write is not cached.
- `backend/ai/fallback_settings.py` and
  `backend/services/optional_traffic_service.py`: unchanged updates/toggles
  return success without writing.
- `backend/services/ghost_seen_v2.py`: compares the stored value and skips an
  unchanged allow-list write.
- `tests/test_outbound_write_minimization.py`: 10 regression tests with
  serialized write/byte measurements, covering known-value upsert skip,
  single-key isolation, legacy shard append/restart compatibility, interaction
  no-op/multi-field writes, Edit attach coalescing, maintenance/snapshot
  dedup and rollback, and small settings toggles.

### 10.3 Tests and results

- Focused: `python3 -m pytest -q tests/test_outbound_write_minimization.py
  tests/test_supabase_bandwidth_hotspots.py` → **24 passed**.
- Broader related suites (interaction, auto-delete, appearance, fallback,
  optional traffic, Ghost Seen, egress, Supabase transport, maintenance,
  snapshot, AED and task routing): **940 passed** in 42.82s.
- Full tracked suite: `python3 -m pytest -q
  --ignore=tests/test_runtime_session_terminal.py
  --ignore=tests/test_settings_persistence_regressions.py
  --ignore=tests/test_provider_failure_classification.py` → **9051 passed, 27
  skipped** in 176.74s.
- `python3 -m compileall -q backend tests/test_outbound_write_minimization.py`
  and `git diff --check` → exit 0.
- Fixture measurements (not production): generic 282,203-byte unrelated
  document untouched with one 52-byte key update; upsert known-value path 0
  writes, one 104-byte change; legacy AED 170 rows 2 changed shards/173,139
  bytes → 1 shard/45,565 bytes; compact interaction document 50,567 bytes with
  0 no-op writes; Edit attach 2 writes (was 3) at 28,826 bytes; maintenance
  61,591-byte document 0 unchanged writes, 61,592-byte change; snapshot 53,132
  bytes repeated 0 writes; small settings unchanged toggles 0 writes.
- Three pre-existing untracked test files were excluded and left untouched;
  they fail independently of this change (`test_runtime_session_terminal.py`
  collection `ImportError`, `test_settings_persistence_regressions.py` fixture
  `AttributeError`, `test_provider_failure_classification.py` 14 provider
  classification assertion failures on this base).

### 10.4 Limitations

- These are offline fixture and source-level results. No production Render
  bandwidth reduction is claimed; a post-deploy comparison is still required.
- Real AI interaction transitions still rewrite the compacted registry
  document, legacy AED still rewrites one quarter-sized shard when it changes,
  scheduled maintenance still persists at boundary/result, and candidate-pool
  timestamp refresh plus partial egress attribution remain unchanged.
- The generic unchanged-write skip uses an in-process known-value cache for
  upsert-capable clients: a cold process sends one atomic upsert for a key it
  has not read or written yet; after a read or successful write, identical
  writes send no request.
- No Render deployment, Supabase schema/migration/RPC change, or
  `DATABASE_ARCHITECTURE.md` edit was made.

### 10.5 Delivery status

- Normal commit created on `main` and pushed to `origin/main`; a post-push fetch
  verifies local `HEAD` and `origin/main` resolve to the exact same commit SHA,
  reported in the task response and `git log origin/main`. No history was
  rewritten and no force-push was used.
- Worktree has no modified or staged tracked files. The three pre-existing
  untracked test files remain preserved and untouched. The temporary pre-ff
  stash `outbound-write-minimization-pre-ff` and `/tmp/outbound-backup` backups
  were retained for recovery.

## 11. Model Maintenance catalog split (2026-12-29)

### 11.1 Root cause and measured section sizes

Each recurring Maintenance cycle wrote the entire `ai_model_maintenance:v1`
document twice (schedule advance and result persistence). Provider catalogs and
their duplicated `last_known_good` copies made that document about 48 KB even
when only small runtime state changed.

Measured on a deterministic 157-model representative document built from the
real `default_state` shape (includes duplicated `models`, `metadata`, `ever_seen`
and `last_known_good`):

- Total serialized document: **48,741 bytes**.
- `catalogs`: **47,935 bytes** (98.3% of the document).
- `catalog.last_known_good`: **22,046 bytes**.
- `catalog.metadata`: **18,213 bytes**; `catalog.models` and
  `catalog.ever_seen`: **3,769 bytes** each.
- Runtime state without `catalogs`: **807 bytes** (including `schema_version`).
- New catalog document with the same catalogs: **47,995 bytes**.

On the existing 260-model large-state regression fixture in
`tests/test_outbound_write_minimization.py`: legacy combined document
**61,591 bytes** -> one-time catalog document **60,823 bytes**, then runtime
state writes of **830 bytes** with no catalog payload. Production payloads were
not directly readable; these are exact offline fixture measurements.

### 11.2 Implementation

Changed files:

- `backend/ai/model_maintenance.py`: added `CATALOGS_DOCUMENT_KEY =
  "ai_model_maintenance_catalogs:v1"`. Runtime document `ai_model_maintenance:v1`
  now excludes `catalogs`; the split catalog document stores `schema_version`,
  `updated_at` and `catalogs` only. Catalog signatures ignore timestamp-only
  changes (`updated_at`), so unchanged catalogs produce zero catalog writes.
  Legacy combined documents remain readable; their catalogs stay in memory and
  migrate on the next persistence. Catalog persistence always lands before the
  runtime document write that drops the embedded copy. A failed catalog write
  blocks the runtime write and leaves the legacy document intact; a failed
  runtime write after a successful catalog write leaves the saved catalog in
  place and retries only the runtime write. An unreadable catalog document
  blocks writes instead of overwriting stored catalogs. In-memory snapshot,
  ordering, provider metadata, recovery state and last-known-good behavior are
  unchanged.
- `tests/test_model_maintenance.py`: extended the in-memory document store
  with per-key write/read failure simulation and added 7 regression tests for
  legacy migration without data loss, runtime-only writes excluding catalogs
  (including a two-write Recovery cycle), semantic catalog write deduplication
  and real catalog changes, catalog-write failure safety, runtime-write failure
  after catalog save, unreadable-catalog write blocking, and cancelled scheduled
  execution keeping runtime-only persistence.
- `tests/test_outbound_write_minimization.py`: updated the large-state
  maintenance test for the one-time catalog migration and measured small
  runtime writes.
- `IMPLEMENTATION_REPORT.md`: this section.

No scheduler cadence, quarantine duration, retry policy, provider discovery,
Cohere handling, Model Testing eligibility, fallback semantics, SQL/schema,
environment or deployment settings were changed.

### 11.3 Tests and results

- Focused: `python3 -m pytest -q tests/test_model_maintenance.py
  tests/test_outbound_write_minimization.py` -> **46 passed**.
- Related suites (maintenance, write minimization, Supabase bandwidth hotspots,
  model tester results, task model routing, automatic fallback contract, AI
  latency instrumentation): **119 passed**.
- Full tracked suite: `python3 -m pytest -q` -> **9,058 passed, 27 skipped,
  5 warnings in 192.26 s**, exit 0.
- `python3 -m compileall -q backend tests/test_model_maintenance.py
  tests/test_outbound_write_minimization.py` -> exit 0.
- `git diff --check` -> exit 0.

### 11.4 Delivery and limitations

- One normal commit on `main`, pushed to `origin/main`; the post-push fetch
  verifies local `HEAD` and `origin/main` resolve to the exact same SHA
  (reported in the task response). No history rewrite or force-push.
- These are offline fixture and source-level measurements. No production
  bandwidth reduction is claimed before a post-deployment measurement.
- Migration adds one catalog-document read at startup and one catalog write on
  the first persistence after upgrade. Routine runtime-only cycles write only
  `ai_model_maintenance:v1`; actual catalog changes add one catalog write.

## 12. Consolidated outbound-bandwidth audit and cooldown-snapshot fix (2026-12-29)

### 12.1 Base, safety and scope

- Pass base: `90a05418aa3811bfd6056841a26554de46993f3f` on `origin/main`,
  fetched explicitly (the repository has no configured fetch refspec for
  `origin`) and checked out in a separate clean linked worktree
  `.work-egress-audit` on branch `audit/outbound-bandwidth`. The primary
  workspace stayed dirty on its own branch and was not reset, cleaned,
  rebased or edited.
- No schema change, migration, environment change, deployment, scheduler
  cadence change, keepalive change, retry-ownership change, governor
  fail-closed change or `DATABASE_ARCHITECTURE.md` access occurred.

### 12.2 Known investigation target: why production `bot_settings` POSTs are
about 23.9 KB while the catalog fixture predicts 807 bytes

`bot_settings` is a key/value table holding several independent JSON documents.
The 807-byte fixture in section 11 measured only
`default_state()` serialized without `catalogs`: its `jobs[*].last_result` is
`{}`, `model_waits` is `{}` and `provider_blocks` is `{}`.

After a Maintenance job runs, the same `ai_model_maintenance:v1` runtime
document still contains no catalogs, but it contains full cooldown snapshots
inside every stored result:

- `backend/ai/model_maintenance.py::_waiting_cooldown_entries` returns up to
  `MAX_WAIT_MODELS = 500` entries, each with `provider`, `model`, `until` and
  `reason` (about 115–150 serialized bytes for typical model ids).
- `_do_provider_update`, `_do_model_refresh` and `_do_model_testing` embed that
  complete list as `waiting_for_cooldown` in their returned result;
  `_apply_test_results` also embeds an uncapped `auth_failures` list (one entry
  per failing model, not per provider) and `skipped_providers` is capped only at
  30 entries.
- `_record_job_result` deep-copies the complete result into
  `jobs[job].last_result`; for `combined`, it also copies each full step into
  the consumed job's `last_result` and stores the complete combined result in
  `last_recovery`. The canonical cooldown map `model_waits` is already stored
  separately, so each active wait can be serialized up to five times: once in
  `model_waits`, once in the job result, twice inside `combined.last_result.steps`
  and once in `last_recovery`.
- Every `_persist_locked` call resends the whole runtime document. A scheduler
  boundary advance (`take_due`, before execution) and result persistence
  (`_record_job_result`) are two writes per cycle; other job edits also rewrite
  the last result.

Measured offline with the real serializer (`separators=(",",":")`,
`sort_keys=True`): with a minimal job state and 160 `rate_limited` waits, the
runtime document is **23,703 bytes** (waiting list 18,881 bytes, canonical
`model_waits` 4,576 bytes, baseline and fields 246 bytes); 200 waits produce
28,423 bytes. With the full four-job default schedule state the same 160-wait
fixture is **30,049 bytes**. This reproduces the observed ~23.9 KB payload
size without any catalog bytes. The production fixture difference is therefore
not a catalog leak but an empty-cooldown/empty-result fixture: the catalog split
worked for catalogs, while the runtime document still grew with duplicated
result snapshots. Branch/function attribution is exact for the runtime document;
the supplied production logs do not include the `bot_settings.key`, so an
independent `ai_chat_interaction_requests:v1` write (a compact single-record
fixture is 24,694 bytes for a 4,096-byte prompt plus a 20,000-byte answer; Edit
attach measured 28,826 bytes) cannot be distinguished per request from size
alone. No interaction record state was removed in this pass.

### 12.3 Implemented optimizations

Changed files:

- `backend/ai/model_maintenance.py`: added `MAX_STORED_WAITING = 10` and
  `_compact_result_for_storage`. Persisted `last_result`, combined
  `last_result.steps` copies, consumed-job `last_result` copies and
  `last_recovery` now keep at most 10 `waiting_for_cooldown` entries and record
  the full count in `waiting_for_cooldown_count`; `auth_failures` is bounded to
  `MAX_REPORT_PROVIDERS` with `auth_failures_count`. The live `model_waits` map,
  `waiting_snapshot()`, recovery/quarantine decisions and the complete result
  returned by `run_manual` are unchanged. Legacy documents remain readable.
- `backend/bot/handlers/ai.py::_maint_result_lines`: displays
  `Waiting for cooldown · <full count>` from `waiting_for_cooldown_count` when
  present, falling back to the list length for legacy/truncated-free results.
- `tests/test_model_maintenance.py`: added regression tests for a real
  `provider_update` run with 60 cooldown entries (live state and returned result
  keep 60, stored/restored snapshot keeps 10 plus count, panel still shows 60)
  and for combined/consumed/`last_recovery` nested copies with `auth_failures`
  bounded without mutating the live result.
- `tests/test_outbound_write_minimization.py`: added a serialized measurement
  test with 160 cooldown waits: **old 33,550 bytes -> new 15,883 bytes**
  (17,667 bytes saved, 52.7%) with long model names; with the full
  default-state short-name script the measured runtime document drops
  **30,049 -> 14,032 bytes** (16,017 bytes saved, 53.3%). Canonical
  `model_waits` remains complete. These are offline fixture numbers, not live
  Render measurements.

### 12.4 Complete outbound-surface audit findings

Measured values come from deterministic fixtures; estimates are marked.
Every row is present on base `90a0541` unless stated.

| # | Finding, source and execution path | Trigger frequency and evidence | Cost (measured/estimated) | Expected savings, confidence, regression risk |
|---|---|---|---|---|
| 1 | Generic `bot_settings` write: `backend/db/client.py::_bot_settings_put_sync` uses atomic `.upsert(on_conflict="key")` and a seeded known-value cache. | Every settings-document write; `tests/test_outbound_write_minimization.py` and `test_supabase_bandwidth_hotspots.py` show unchanged writes 0 requests and one small change 1 upsert. | One small payload per actual change; unrelated large keys untouched (measured 52-byte key change, 104-byte body). | Already optimized in `0ae2f74`/`732a6a1`; no further change. High confidence; low risk. |
| 2 | Maintenance runtime duplication: `backend/ai/model_maintenance.py::_do_*` -> result `waiting_for_cooldown` -> `_record_job_result` (`last_result`, combined steps, consumed steps, `last_recovery`), plus unbounded `auth_failures`. | Each scheduled boundary advance and job result persistence; reproduced with 60/160 waits in new tests. | Measured 30,049-byte runtime doc (160 waits, full default jobs); 160-wait long-name fixture 33,550 bytes before this pass. | **Implemented batch:** bound stored snapshots to 10 entries plus count and auth list to 30; measured 30,049 -> 14,032 / 33,550 -> 15,883; live state kept. High confidence; low risk (persisted report only). |
| 3 | Catalog split: `_catalog_signature` ignores timestamps, `_persist_locked` writes split catalog only on semantic change; runtime excludes catalogs. | Catalog refresh cycles; `test_catalog_document_written_only_on_semantic_catalog_change` shows 1 write for 3 refreshes, 2nd only on added model. | Legacy 48,741 bytes; catalog doc 47,995 bytes; runtime baseline 807 bytes; no catalog bytes on runtime writes. | Split is effective for catalogs; verified tests. No further change; retained as prerequisite for #2. High confidence; low risk. |
| 4 | Canonical maintenance cooldown state: `model_waits` in `_state`, `_active_skip_pairs`, `_recompute_recovery_due_locked`, `waiting_snapshot`. | Every scheduled/manual test run and recovery decision; tests assert wait/retry/quarantine persistence. | Up to 500 waits/provider; measured 4,576 bytes for 160 short waits; required for correctness. | Must not be removed; no change. High confidence; risk of weakening cooldown if changed. |
| 5 | Interaction registry: `backend/ai/chat_interaction.py::_render_document`, `_storage_record`, `register_request`, `update_request`; full 100-record document rewritten for every lifecycle transition and follow-up update. | Every AI interaction register/status/helper-sent/running/delivering/completed/closed/dismiss and each follow-up; `test_supabase_bandwidth_hotspots.py` and `test_outbound_write_minimization.py` measure writes/no-op. | Compact single Replace fixture 24,694 bytes doc / ~24.8 KB body (4,096 prompt + 20,000 answer); Edit attach fixture 28,826 bytes; full raw `response_text` and rendered chunks are both required when different. | No safe low-risk shrink found without dropping required follow-up/restore state or splitting storage keys; left unchanged. High confidence in cost; high regression risk if truncated. |
| 6 | Test snapshot: `backend/ai/test_snapshot.py::build_snapshot/save_snapshot/_fitted`; complete snapshots written only when complete and semantically changed, 512 KB hard cap. | One write per changed complete Test Modules run; dedup fixture shows repeated identical snapshot 0 writes. | Measured 53,132 bytes for 140 models; bounded at 512 KB; partial runs save none. | Required for Test Modules result/history; no proven safe reduction without removing results. No change. High confidence; high risk. |
| 7 | Candidate pool: `backend/ai/candidate_pool.py::publish` writes complete bounded feed (`ai_model_candidates:v1`) after complete runs. | Complete Test Modules/refresh-test results; not a periodic poll. | Bounded 32 providers × 256 models; typically a few KB; `published_at` refreshes restore freshness. | No change; dedup would stale the 24 h restore contract. High confidence; low-risk skip. |
| 8 | TaskScheduler wakes: `backend/ai/task_scheduler.py::run_once` reads retries + `next_run_hint_state`; skips `list_due_tasks` only when hint is known future/empty. `WAKE_INTERVAL_SECONDS=60`. | Every scheduler wake (~2,880/day); `test_task_scheduler_next_hint.py` verifies 2 reads per idle wake and no skipped retries. | 2 repository reads/wake (~5,760 rows/day estimated, small response); due sweep only on due/unknown hint. | Already optimized in `0ae2f74`; further reduction needs cadence change (protected). No change. High confidence; low risk. |
| 9 | ProfileScheduler minute tick: `backend/profile/scheduler.py::_cron_loop` / `ProfileEngine.updater` reads bio/username state each active minute; dedups unchanged rendered profile; inactive engine is unregistered. | Every minute while an engine is active (~1,440 reads/day per active profile field); `ProfileEngine` tests. | Small `bio_state`/`username_state` rows (measured production endpoint counts in section 3; source unchanged). | Required for inactive detection and unchanged-value dedup; no change. High confidence; risk of profile drift if cached. |
| 10 | Dashboard polling: `src/App.tsx::loadOverview` calls `api.saves()` + `api.bio()` every 30 s; `loadLogs` only while Logs tab active. | 2 API requests/30 s while dashboard open (~5,760/day); logs 1/30 s only on tab. | `/api/saves` limit 50 + bio row; responses small (not measured live); optional `dashboard_reads` control can turn both off fail-closed. | None without changing UI freshness or polling cadence; no change. High confidence; low risk. |
| 11 | Provider HTTP lifecycle: `backend/ai/providers/openai_compat.py` and `gemini.py` lazily cache one `httpx.AsyncClient` per provider (TLS/connection reuse across calls); `shutdown` only drops reference. `model_discovery.py` creates a fresh async client per discovery fetch. | Provider chat calls reuse connections; discovery fetches run per provider refresh (default 6 h + manual/recovery), not per message. | Discovery TLS setup per refresh is small/rare; no retry loop in provider (single attempt; manager owns fallback). | No change; sharing discovery client would need explicit close/lifecycle management and saves only rare handshakes. Medium confidence; low value; low risk to leave. |
| 12 | Provider fallback/retry probes: `ProviderManager` owns bounded attempt/fallback; maintenance skip pairs and cooldown/recovery avoid retesting quarantined/auth-blocked models. | Each AI request fallback and maintenance test cycle; tests cover 429 escalation, quarantine skip, auth no-auto-retry, recovery-only testing. | No extra user-triggered polling; maintenance now persists smaller result snapshots. | Retry ownership and fail-closed behavior preserved; no change. High confidence; high risk if changed. |
| 13 | Telegram MTProto/keepalive/media: `backend/helper/client.py` and `backend/bot/client.py` instrument `Connection` via `egress.telegram_connection_class`; `backend/runtime/telethon_traffic.py` wraps stream send/recv; upload/download hooks count payload. Keepalive/reconnect unchanged. | Continuous self/helper connections; media uploads/downloads only for actual media operations. | Stream counters count encoded frames (send/recv), not TCP/TLS/DNS/retransmissions or bytes buffered at close; payload counters count file payload only. | No connectivity/keepalive change. Instrumentation blind spots documented below; no change needed for bandwidth. High confidence; must not touch keepalive. |
| 14 | Supabase Storage: AED `store_media_snapshot` (downloads Telegram media, reserves bytes, uploads object) and `_delete_media_object`; appearance `_upload_sync` reserves bytes and records exact upload, `_delete_sync` removes objects; downloads/list via Storage API. | Only archive/appearance actions; no polling. Uploads are governed by `outbound_bandwidth_service` pre-transfer. | Object payload measured by reservation/record for uploads; Storage `remove`/`list`/`download` have no HTTP-hook attribution (see #16). | No change; deletions/listing are required maintenance actions, not recurring traffic. High confidence; risk of breaking archive if altered. |
| 15 | Outbound bandwidth governor / emergency: `outbound_bandwidth_service.reserve_outbound_bytes` and `_reserve_locked` do read-before-reserve, update, then read-after-confirm on `panel_settings.outbound_bandwidth_state`; `egress_emergency` admission only peeks at governor state and env, no second ledger. | Every governed non-text upload transfer; not per message/poll. | Each reservation ~3 `panel_settings` REST operations (load, update, confirm) plus policy reads; small JSON state; fail-closed. | Protected fail-closed contract; no caching/removal. No change. High confidence; high risk if weakened. |
| 16 | Egress attribution coverage: `egress_attribution` hooks PostgREST httpx client, provider/discovery/TTS/STT/Render httpx clients, Telegram connection classes and ASGI responses; counters opt-in (`RENDER_EGRESS_ATTRIBUTION=1`), flush on existing heartbeat. | Only when enabled; all counters bounded/process-local. | Blind spots: Supabase Storage SDK requests (no event hooks installed in `db/transport.py`/Storage client; only explicit call-site records cover some uploads), MTProto TCP/TLS/DNS/retransmit/wire overhead, protocol tag/obfuscation-header bytes, kernel-buffered bytes at close; unmeasured operation counters exist. | No extra timer or network added; gaps reported for future instrumentation. No change. High confidence in gaps; low risk. |
| 17 | Small durable settings: `fallback_settings.update`, `optional_traffic_service.set_enabled`, `content_language`, `chat_modes` writes only on real changes. | Settings toggles/language/mode changes only; fixtures show unchanged toggles 0 writes and sub-1 KB documents. | <1 KB per change; no periodic writes. | Already optimized/compact; no change. High confidence; low risk. |
| 18 | Legacy AED shard persistence: `backend/db/client.py::_aed_save_shards_sync` still does per-changed-shard select then update/insert (bypasses known-value atomic upsert); dedicated tables are the normal mode after the migration probe. | Only pre-migration legacy shard mode and actual changed archive rows; 1 changed shard per append. | Measured 170-row fixture: one changed shard/45,565 bytes vs old 2 shards/173,139 bytes. | No change needed for dedicated-table deployments; legacy path is bounded and already single-shard; high confidence, low risk to leave. |

### 12.5 Tests and results

- Focused: `PYTHONPATH=/tmp/pydeps3:. python3 -m pytest -q
  tests/test_model_maintenance.py tests/test_outbound_write_minimization.py
  -p no:cacheprovider` -> **49 passed** (including 3 new regression tests).
- Related suites command (maintenance, outbound write minimization, Supabase
  bandwidth hotspots, task scheduler/next hint, egress attribution/ASGI,
  outbound governor, bandwidth panel, interaction/auto-delete): **295 passed,
  2 failed** in the combined run; both failures are pre-existing interaction
  follow-up tests (`test_answer_is_wrong_actual_callback_payload_runs_correction_and_edits_same_message`
  and `test_followup_duplicate_click_is_ignored_while_ai_request_is_running`).
  Running `tests/test_chat_interaction_modes.py` alone -> **72 passed**; the
  failures are cross-suite test-isolation noise and not caused by this batch
  (no interaction files changed).
- Full tracked suite: `PYTHONPATH=/tmp/pydeps3:. python3 -m pytest -q
  -p no:cacheprovider` -> **9,061 passed, 27 skipped, 5 warnings in 220.82 s**,
  exit 0 (was 9,058 passed before the 3 new tests).
- `PYTHONPATH=/tmp/pydeps3:. python3 -m compileall -q backend tests` -> exit 0;
  `git diff --check` -> exit 0.

These are offline fixture and source-level results; no live Render,
Supabase, Telegram or provider measurement was performed.

### 12.6 Remaining unknowns and verification gaps

- Production logs supplied with the task do not include `bot_settings.key`, so
  the exact per-request split between `ai_model_maintenance:v1` and
  `ai_chat_interaction_requests:v1` cannot be proven from source alone. The
  23.9 KB target is reproduced exactly by the maintenance runtime cooldown
  duplication (section 12.2) and that is what this batch bounds; the compact
  interaction document remains a separate ~24 KB candidate requiring key-level
  production attribution before any state-removal tradeoff is considered.
- No post-deploy bandwidth reduction is claimed. A production comparison after
  deployment should show smaller `ai_model_maintenance:v1` bodies whenever
  model waits exist; `waiting_for_cooldown_count` and the live
  `waiting_snapshot()` preserve UI and cooldown behavior.
- No Render deployment, Supabase schema/migration/RPC change, scheduler cadence
  change, or `DATABASE_ARCHITECTURE.md` edit was made.

## 13. Maintenance recovery snapshot deduplication (2026-12-29)

### 13.1 Base, scope and behavior changed

- Base: `302532a06d8ee0eca43c07fca716770daf19d44b` on clean local `main`,
  synchronized with freshly fetched `origin/main`; no stashes, untracked files
  or extra non-bare worktrees. Work stayed in the primary main worktree.
- `backend/ai/model_maintenance.py`: added `_compact_recovery_for_storage`.
  `_record_job_result(..., recovery=True)` now stores this small summary in
  `last_recovery` instead of a second copy of the full recovery result. The
  canonical bounded result remains in the target job's `last_result`
  (`jobs["combined"].last_result` or `jobs["model_testing"].last_result`).
  `last_recovery` keeps scalar diagnostics (`ok`, `partial`, `recovery_status`,
  `workflow`, `testing_skipped`, `passed`, `source`, `error`, timestamps, etc.),
  nested counter dicts and one summary per step. List fields such as
  `waiting_for_cooldown`, `auth_failures`, `partial_failures`, `providers` and
  `recovered` become their `*_count` values; no cooldown or failure list is
  persisted twice.
- `_normalize_job` now runs `_compact_result_for_storage` when loading a
  persisted `jobs[*].last_result`, so legacy oversized cooldown/auth snapshots
  are compacted in memory. `_normalize_state` now runs
  `_compact_recovery_for_storage` when loading `last_recovery`, so legacy full
  recovery snapshots normalize into the summary shape. Loading itself performs
  no write; the next legitimate state write persists the compacted document.
  `model_waits`, `provider_blocks`, `providers` and the catalog documents are
  copied unchanged.
- The pre-execution recovery boundary write in `take_due` is unchanged. Retry
  intervals, quarantine policy, discovery behavior, ProviderManager health,
  recovery deadlines and recovery decisions are unchanged. No new scheduler,
  executor, Telegram client or update loop was added.

### 13.2 Compatibility and safety guarantees

- Existing readers keep working: no production consumer reads
  `last_recovery` lists; the Glass panels read `jobs[*].last_result` and
  `service.waiting_snapshot()`, which are unchanged. The job panel, combined
  panel, `_maint_result_lines` and `waiting_for_cooldown_count` behavior are
  intact. A legacy `last_recovery: {"ok": false}` still loads as
  `{"ok": false}`.
- The canonical job result stays the full bounded persisted result (at most
  `MAX_STORED_WAITING = 10` waits and `MAX_REPORT_PROVIDERS = 30` auth failures
  per result/step, with full counts). The live `model_waits` map,
  `waiting_snapshot()` and `provider_blocks` keep every entry.
- Recovery boundary crash safety is preserved: `take_due` still persists the
  advanced schedule/cleared `recovery_due_at` before execution starts, and the
  result is persisted after execution.

### 13.3 Before/after fixture sizes

The deterministic fixture stores the full four-job schedule state, 60 or 100
live cooldown waits in `model_waits`, a combined recovery result with three
steps, 45 auth failures and a duplicate `last_recovery`. "Before" is the
`302532a` behavior where `last_recovery` is a copy of the compacted combined
result; "after" is this change. Sizes are UTF-8 bytes from the real serializer
(`separators=(",",":")`, `sort_keys=True`); request-body bytes are the
simulated PostgREST upsert body
`{"key":"ai_model_maintenance:v1","value":<document>,"value_type":"str"}`.

| Fixture | Runtime document before | Runtime document after | Saved | Simulated request body before | Simulated request body after | Saved |
|---|---:|---:|---:|---:|---:|---:|
| 60 cooldown waits | 23,976 | 18,275 | 5,701 (-23.8%) | 27,415 | 20,858 | 6,557 (-23.9%) |
| 100 cooldown waits | 27,425 | 21,724 | 5,701 (-20.8%) | 31,264 | 24,707 | 6,557 (-21.0%) |

These are offline fixture measurements with synthetic providers/waits, not
production telemetry.

### 13.4 Tests and results

- `tests/test_model_maintenance.py`: updated the combined-result contract test
  for the compact `last_recovery` summary; added regressions for legacy
  oversized snapshot compaction on load and next write, recovery boundary
  persistence before execution with compact post-execution summary, and five
  consecutive provider-wide 429 failures producing the existing 600-second
  quarantine with recovery resuming after expiry. Existing tests continue to
  cover catalog separation, retry scheduling, cooldown and quarantine behavior.
- `tests/test_outbound_write_minimization.py`: added parametrized 60/100 wait
  measurements of runtime document and simulated PostgREST body size, and
  assertions that lists are not duplicated into `last_recovery`.
- Focused: `PYTHONPATH=/tmp/pydeps:. python3 -m pytest -q -p no:cacheprovider
  tests/test_model_maintenance.py tests/test_outbound_write_minimization.py` ->
  **54 passed**.
- Related suites (maintenance, outbound write minimization, Supabase bandwidth
  hotspots, task scheduler/next hint, egress attribution/ASGI, outbound
  governor, bandwidth panel, automatic/dynamic/shared fallback, request storm
  regressions): **292 passed**.
- Full tracked suite: `PYTHONPATH=/tmp/pydeps:. python3 -m pytest -q
  -p no:cacheprovider` -> **9,066 passed, 27 skipped, 5 warnings in 209.47 s**,
  exit 0 (was 9,061 passed before the 5 new test cases).
- `PYTHONPATH=/tmp/pydeps:. python3 -m compileall -q backend tests` -> exit 0;
  `git diff --check` -> exit 0.

### 13.5 Remaining measurement limitations

- No production bandwidth savings are claimed. Compare complete Render hourly
  windows and Supabase request telemetry after deployment; production logs
  supplied earlier did not include `bot_settings.key` or request bodies.
- Fixture results depend on the synthetic wait/auth/report shapes and do not
  include catalogs (kept in the separate catalog document) or other
  `bot_settings` documents.
- Legacy documents stay in legacy form until the next legitimate state write,
  by design; no extra startup write was added.
- Any future external consumer that needs full recovery lists must read the
  canonical `jobs[target].last_result` or `waiting_snapshot()`; no such reader
  exists in the repository today.

## 14. Stored-result compaction, `/models` audit, Telegram RPC attribution and Render coverage (2026-12-29)

### 14.1 Base and scope

- Verified base before editing: `0037863a05c9cc205d8195bce549dae524588541` on
  clean local `main`, synchronized with freshly fetched `origin/main`; no
  stashes, untracked files or worktree changes were present.
- Only the four requested workstreams were touched. No database schema,
  migration, RPC, scheduler cadence, retry/cooldown/quarantine policy,
  `DATABASE_ARCHITECTURE.md`, or production setting was changed.

### 14.2 Root causes and implementation

- **WS1 — compact stored maintenance results.** `model_refresh.last_result`
  persisted each provider's full `added`/`removed`/`returned`/
  `metadata_changed` arrays already summarized by top-level lists and counters,
  plus full skipped-provider objects; `model_testing.last_result` persisted
  display-name boilerplate in its provider/skipped lists and a duplicate nested
  `summary` where produced. Storage-only compaction now runs in
  `_compact_result_for_storage(result, job)` (including combined steps and
  legacy load normalization): refresh provider/partial-failure entries drop
  only duplicated change arrays; skipped provider entries keep identity, reason,
  status/recovery/cooldown fields and drop display-name/constant/falsy fields;
  testing providers keep provider/status/validated, skipped entries are
  compacted the same way, and nested summary keys identical to top-level values
  are removed. `provider_update.providers` is untouched. Live results and
  cooldown/recovery decisions are unchanged, and no-op writes remain suppressed.
- **WS2 — duplicate provider `/models` requests.** Root cause is two distinct
  operations: `probe_provider()` validates a key with a lightweight request
  (10s timeout, Gemini `pageSize=1`, body ignored, non-401/403/transport outcomes
  classified `available_unverified`), while `fetch_models(force_refresh=True)`
  retrieves the complete catalog (15s timeout, Gemini pagination `pageSize=100`
  up to 10 pages, body parsing/filtering, module-level status/source/error/cache,
  fallback catalog). Reusing the probe response would break validation semantics,
  pagination/catalog completeness, timeout and failure classification (including
  not turning a 429 into success). The flow was therefore intentionally left
  unchanged; regression tests prove existing request counts and behavior.
- **WS3 — Telegram RPC egress attribution.** Added bounded, always-on category
  attribution in `backend/runtime/telethon_traffic.py`. Existing sender
  `MessagePacker.get` and `connection.send` are wrapped (no new client/listener/
  loop/scheduler); request type names map to fixed categories (`upload`,
  `download`, `message_send`, `message_edit`, `history`, `updates_sync`,
  `protocol_ack`, `keepalive`, `auth_session`, `other`). Successful sends record
  encrypted payload length: homogeneous batches are exact per category, mixed
  batches record `mixed_batches`/`mixed_payload_bytes` and proportional
  `estimated_payload_bytes`, and direct unbatched sends are
  `unclassified_payload_bytes`. Existing stream byte counts and
  `TELETHON_TRAFFIC` remain; a bounded `TELETHON_RPC_ATTRIBUTION` summary is
  emitted by the existing 5-minute diagnostics flush. No content, credentials,
  session data, files or identifiers are logged.
- **WS4 — Render reconciliation coverage.** Documented the source-backed
  measured/unmeasured traffic map in `INVESTIGATION.md` section 8. Fixed the
  one safe uncovered HTTP client: `render_bandwidth_sources_diagnostic.py`
  now adds `egress.async_client_kwargs(egress.RENDER_API, "render")`. Remaining
  gaps (TCP/TLS/headers/DNS/retransmits, Supabase Storage/auth SDK clients,
  MTProto encryption/TCPFull framing, mixed-batch estimates, websocket/OS
  traffic) are documented rather than hidden by invasive interception.

### 14.3 Exact files changed

- `backend/ai/model_maintenance.py`
- `backend/runtime/telethon_traffic.py`
- `backend/services/render_bandwidth_sources_diagnostic.py`
- `tests/test_model_maintenance.py`
- `tests/test_outbound_write_minimization.py`
- `tests/test_telethon_traffic.py`
- `tests/test_render_bandwidth_sources_diagnostic.py`
- `INVESTIGATION.md`
- `IMPLEMENTATION_REPORT.md`

### 14.4 Measurements and request counts (offline fixtures)

- **WS1 fixture** (16 providers x 6 models, 6 skipped cooldown providers, 160
  live `model_waits`; deterministic JSON `separators=(",",":")`,
  `sort_keys=True`): runtime document **30,553 -> 25,899 bytes** (-4,654,
  -15.2%); simulated PostgREST body **34,216 -> 29,022 bytes** (-5,194,
  -15.2%); `model_refresh.last_result` **11,634 -> 8,158 bytes**;
  `model_testing.last_result` **4,264 -> 3,086 bytes**. This fixture is larger
  than the supplied production snapshot and is not a production measurement;
  the supplied production sizes (`model_refresh` ~6,022 B, `model_testing`
  ~3,147 B) were not live-captured after this change.
- **WS2 request counts** (real httpx transport doubles; combined workflow with
  model-testing stubbed): success **2 -> 2** (probe + fetch); HTTP 429
  **2 -> 2** and refresh records `rate_limited`/429, not success; timeout
  **2 -> 2** with probe `available_unverified` and refresh `temporary`/
  `discovery_failed`; automatic recovery auth failure **1 -> 1** (refresh gate
  skips after probe); active cooldown/quarantine **0 requests**, then recovery
  after 600s resumes with **2** requests. No request reduction was implemented.
- **WS4 coverage:** see `INVESTIGATION.md` section 8 for the complete source
  map, exact gaps and estimated-vs-exact distinctions.

### 14.5 Tests and checks

- Focused suites (`test_model_maintenance.py`, `test_outbound_write_minimization.py`,
  `test_telethon_traffic.py`, `test_egress_attribution.py`,
  `test_egress_nat_attribution.py`, `test_render_bandwidth_sources_diagnostic.py`):
  **206 passed** in 3.37s.
- Full tracked suite `.venv/bin/python -m pytest -q`: **9,082 passed,
  27 skipped, 5 warnings in 208.03s**, exit 0.
- `.venv/bin/python -m compileall -q backend tests`: exit 0.
- `git diff --check`: exit 0.
- No live deployment, production telemetry comparison or production bandwidth
  claim was made.
