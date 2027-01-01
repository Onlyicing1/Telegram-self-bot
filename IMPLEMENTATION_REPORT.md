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

## 12. Username state minute-traffic optimization (2027-01-01)

### 12.1 Base and scope

- Base commit: `90a05418aa3811bfd6056841a26554de46993f3f` (`main` and
  `origin/main` matched; tracked worktree clean; existing stashes preserved).
- Scope: recurring `username_state` Supabase traffic only. No schema, SQL, RPC,
  environment, Render, deployment, or `DATABASE_ARCHITECTURE.md` changes.

### 12.2 Implementation

- `backend/db/client.py`: added a bounded process-local cache for
  `username_state` configuration (300-second TTL, 128-entry cap, per-owner
  single-flight lock). Successful reads only are cached; failed reads are not
  cached and return no default configuration. `update_username_state`
  invalidates the owner's cache after every in-process settings change.
  `get_or_create_username_state` uses the cached read/create path and preserves
  the existing default row and fallback behavior.
- `backend/username/engine.py`: added `UsernameProfileEngine`, which renders
  `{time}` locally each minute, keeps the last applied value and pending
  update in process memory, seeds the baseline from persisted `last_name`, and
  does not write `last_name` or `updated_at` on minute changes. Per-owner locks
  prevent concurrent update attempts from duplicating work. Success and
  failure hooks advance or clear the pending state only at the Telegram
  result boundary.
- `backend/profile/scheduler.py`: added minimal success/failure hooks for
  registered engines and extracted the existing tick body into `_run_tick`
  without changing the shared scheduler cadence, single merged
  `UpdateProfileRequest`, or Bio behavior. Failure, timeout, FloodWait,
  cancellation, no-client and Bio-guarded username-only paths notify the
  engine, so failed Telegram updates retry on the next tick.
- `backend/services/username_service.py`: `do_show` displays the in-memory
  last-applied value when present and otherwise the persisted baseline, so the
  status page does not show a misleading stale value. Templates, mood, text,
  activation and all panels/tools continue through the existing service paths.
- `tests/test_username_state_traffic.py`: 12 focused regression tests covering
  repeated minute ticks, local timezone rendering, immediate in-process
  configuration/activation changes, external changes after the TTL, failed
  Telegram retry (error and timeout), show/status output, restart baseline,
  uncached failed reads, concurrent cache misses, concurrent update attempts,
  and combined Bio + Username behavior.

### 12.3 Tests and results

- Focused new suite: `python3 -m pytest -q tests/test_username_state_traffic.py`
  -> **12 passed**.
- Focused related suites (`test_username_state_traffic.py`,
  `test_15_bio_username.py`, `test_profile_scheduler_inactive.py`,
  `test_bio_guardian.py`, `test_51_execution27.py`) -> **48 passed,
  23 skipped**.
- Related regression suites (`test_tool_health_audit.py`,
  `test_supabase_bandwidth_hotspots.py`,
  `test_outbound_write_minimization.py`, `test_model_maintenance.py`,
  `test_retrieve_owner_isolation.py`) -> **136 passed**.
- Full tracked suite: `python3 -m pytest -q` -> **9,069 passed, 27 skipped,
  1 failed**. The failure is
  `tests/test_memory_repository_supabase.py::test_query_parses_expires_at_and_metadata`:
  its fixture expires a memory row at `2027-01-01T00:00:00+00:00`, which is
  expired at the current date. Re-running that single test in a clean detached
  worktree at baseline `90a05418aa3811bfd6056841a26554de46993f3f` fails the
  same way, so it is pre-existing and unrelated to this change.
- `python3 -m compileall -q backend tests/test_username_state_traffic.py` ->
  exit 0.
- `git diff --check` -> exit 0.

Offline fixture measurements from the focused tests (not production data):

- Five minute ticks with unchanged configuration: **1 GET and 0 PATCHes** on
  `username_state`, with five correct Telegram `first_name` updates. The
  previous behavior issued one GET and one PATCH per tick (5 GETs, 5 PATCHes).
- Steady minute ticks therefore show **4 fewer GETs and 5 fewer PATCHes over
  5 ticks** in the fixture (80% fewer GETs, 100% fewer minute PATCHes); an
  in-process configuration write invalidates the cache once, and external
  changes become visible after at most the 300-second TTL.
- Failed Telegram update: first tick sends once and fails, second tick retries
  the same rendered value and succeeds, third tick sends nothing; zero
  `username_state` PATCHes.

### 12.4 Remaining risks and delivery

- External changes made outside this process are visible only after the
  bounded TTL (up to 300 seconds).
- Persisted `last_name` no longer advances on every successful minute update;
  it remains the restart baseline. Before the first successful tick after a
  restart, `do_show` reports that persisted baseline, and the first tick
  re-applies the current render if it differs.
- Failed reads skip the tick and are not cached; the next tick retries the
  read. Existing fallback behavior on write failures is preserved.
- Production GET/PATCH reduction is not claimed from these offline tests; a
  post-deployment observation is required.
