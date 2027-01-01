# Implementation report — Remaining P1 Bandwidth Optimizations (2027-01-01)

## 1. Status and baseline

**Stage completed:** source-verified P1 outbound-bandwidth investigation,
safe application-level reductions, regression tests, validation and delivery
on `main`.

**Baseline:** `Onlyicing1/Telegram-self-bot`, branch `main`, at `2a6dc6c`
(includes P0-1 `275316c4be955311c25e931980fe7ed0308e4a16` and the existing
P0-2 partial index state). P0 work was not repeated. No schema, SQL,
migration, RPC, production Supabase, Render configuration, environment
variable, secret, `DATABASE_ARCHITECTURE.md` or historical documentation
change was made. Existing architecture and unrelated untracked files were
preserved.

No production bandwidth savings are claimed. Production endpoint totals in
the request are observed endpoint metrics without production caller
attribution; local test results and projections are labelled separately.

## 2. P1 items, root causes and changes

### 2.1 Implemented

| Item | Proven root cause | Change |
|---|---|---|
| AI task/occurrence point reads | `get_task`, `get_occurrence`, `delete_task` used `maybe_single()`, which makes PostgREST return 406 PGRST116 for legitimate missing rows | Use `.limit(1)`; existing record mapping handles list/dict/None. |
| Scheduler retry polling | `_run_due_retries` ran the full `list_due_retry_occurrences` query on every wake even with no due retry | Added `retry_hint_state`; cached healthy earliest `retry_pending.retry_at` for 300 s (32-owner bound, `scheduler_wake` label, generation-guarded fills); scheduler skips the full query only for a known `None`/future hint. Due, unknown and failed reads still query authoritatively and keep claim CAS. |
| Empty waiting-answer reads | Every owner reply queried `list_waiting_answer_occurrences` even with no parked question | Added owner-scoped negative cache for healthy durable empty results only (300 s, 32-owner bound); invalidated write-through on occurrence mutations/resume/delete; non-empty and failed reads are never cached. |
| Retry outcome notification read | Untrusted retry path read occurrence then task; default tasks opt out of notifications, so the occurrence GET was wasted | Read task first for untrusted callers and prove opt-out before reading occurrence. Eligible tasks still confirm persisted occurrence status before sending; trusted/foreign-row guards unchanged. |
| Startup STT+TTS config | `_provision_media_engines` called STT and TTS helpers that each read the same `ai_config` row | Read `ai_config` once and pass the snapshot to both helpers; helpers retain their own read if called without a snapshot; failed read remains `None` for existing degradation. |
| Repeated candidate pool publish | Complete Test Modules runs rewrote an identical candidate document | Added process-local semantic signature excluding `published_at` (includes `providers`/`tested_available`) and writer identity; identical fresh documents skip the write until 23 h (`MAX_AGE_S - 3600`), then rewrite before the 24 h boundary; failed writes are not remembered and content changes rewrite immediately. |

### 2.2 Investigated, not changed

- **`ai_task_occurrences` PATCH 3,543:** claim CAS, terminal transition CAS
  and multi-action crash checkpoints; single-action per-action checkpoint is
  already skipped. No unchanged-value write proven; suppressing would weaken
  duplicate/recovery guarantees.
- **`username_state` PATCH 1,437 (~200 KB):** `ProfileEngine.updater` renders
  minute-resolution `{time}` and `username_service` already semantically
  dedups unchanged values. Remaining writes are intentional visible changes.
  `get_username_state` intentionally uncached (existing test contract).
- **`panel_settings` GET 521:** existing 5-minute policy snapshot cache;
  reservation precheck/authoritative reserve/confirm and policy-floor
  read/write/confirm are required fail-closed authority. No safe reduction.
- **`ai_config` GET 738:** trigger cache already reuses 30 s snapshot;
  handler/web/engine-restore reads not proven redundant. Only the startup
  STT/TTS duplicate was removed.
- **`bot_settings` other keys:** snapshot save and model maintenance already
  semantic-dedup; known-value settings PUT skip/upsert already present. P0-1
  documents were not repeated.
- **`ai_tool_history` POST 796 (~237 KB):** one insert-only audit row per
  executed tool call; no duplicate/reconstructable record found.
- **`storage3` / MTProto egress gaps:** Supabase Storage client calls bypass
  httpx egress hooks in appearance/AED/anti-edit paths (uploads manually
  `record_exact` only in appearance/AED); MTProto/TLS/DNS/TCP/kernel bytes
  are unmeasured. Diagnostic remains disabled; Render config untouched.

### 2.3 Blocked / evidence missing

- **`rpc/api_credential_pool` 1,564:** source paths are startup/all-settings
  STT/TTS `prepare` loads plus credential-management `refresh_provider`.
  Reload is the refresh contract; STT/TTS overlap (Gemini/Speechmatics) is
  loaded separately by each pool per apply, but sharing without an invalidation
  contract could serve stale credentials. Exact production boot/reconnect/
  settings split is unavailable, so left unchanged.
- **Production attribution:** no production request/payload logs or current
  Render destination/byte composition; observed endpoint totals cannot be
  attributed to specific callers, and historical ~99.8% NAT is not current
  evidence.
- **Unrelated pre-existing test failures:** at the current clock (2027-01-01
  UTC midnight window) two pre-existing time-sensitive tests fail on baseline
  (`tests/test_40_usage_read_side.py::test_daily_usage_read`,
  `tests/test_memory_repository_supabase.py::test_query_parses_expires_at_and_metadata`);
  they are unrelated and unchanged. Three pre-existing untracked test files
  remained untouched.

## 3. Changed files

| File | Change |
|---|---|
| `backend/ai/database/task_repository.py` | `limit(1)` point reads; retry-hint cache and waiting-answer negative cache with generation safety and write-through invalidation. |
| `backend/ai/task_scheduler.py` | Retry hint consumption and safe skip of due-retry query. |
| `backend/ai/task_notifications.py` | Untrusted caller proves task opt-out before occurrence confirmation read. |
| `backend/runtime/supervisor.py` | One startup `ai_config` snapshot passed to persisted STT/TTS applies. |
| `backend/ai/candidate_pool.py` | Semantic publish dedup with 23 h refresh and failed-write retry. |
| `tests/test_p1_bandwidth_optimizations.py` | New regression coverage for all implemented P1 reductions, invalidation, TTL, failure and owner isolation paths. |
| `tests/test_task_scheduler_next_hint.py` | Updated idle/future wake query-count expectations. |
| `tests/test_task_next_run_hint_cache.py` | Updated `scheduler_wake` count for cached retry hint. |
| `tests/test_task_request_optimizations.py` | Updated notifier untrusted read-order expectations and opt-out skip assertion. |
| `tests/test_editor_fallback_catalog_regressions.py` | Fake query adds `limit()` required by point reads. |
| `INVESTIGATION.md` | Replaced in full with current P1 investigation state. |
| `IMPLEMENTATION_REPORT.md` | Replaced in full with this delivery state. |

## 4. Validation

- Focused suites passed after the final changes, including
  `tests/test_p1_bandwidth_optimizations.py`,
  `tests/test_task_request_optimizations.py`, `tests/test_task_hardening.py`,
  `tests/test_stage16.py`, `tests/test_stage9.py`,
  `tests/test_task_trigger_events.py`, `tests/test_task_scheduler_next_hint.py`,
  `tests/test_task_next_run_hint_cache.py`,
  `tests/test_editor_fallback_catalog_regressions.py`,
  `tests/test_task_occurrence_retry_query.py`, model candidate pool, STT/TTS
  settings and media engine settings regression files.
- Full tracked test suite run (excluding the three pre-existing untracked
  files): `9157 passed, 27 skipped, 2 failed`; both failures are the
  pre-existing UTC-midnight-sensitive tests noted in §2.3. All P1 and
  report-document tests passed.
- `python3 -m compileall -q backend tests` passed.
- `git diff --check` passed; full diff reviewed for unrelated changes and
  correctness.
- Local before/after measurements and projections are listed in
  `INVESTIGATION.md` §7: point-read 406 removal, 3-wake scheduler requests
  4 -> 2, empty waiting-answer requests 2 -> 1, untrusted opt-out notifier
  GETs 2 -> 1, identical candidate publish writes 2 -> 1, startup STT+TTS
  config GETs 2 -> 1. These are local test/fixture results only.

## 5. Delivery verification

Committed on `main` and pushed to `origin/main`; remote HEAD/ancestry and
clean tracked worktree verified after push in the final delivery output.
Existing unrelated untracked files remain untouched.

## Appendix — AI latency trace example contract

The documented example required by `tests/test_ai_latency_instrumentation.py`
is preserved verbatim:

AI_LATENCY_TRACE id=9f3a1c7d2e40 outcome=success total_ms=1619.8 stage_count=11 dropped=0 skipped=0 provider=gemini model=gemini-2.5-flash provider_calls=2 provider_retries=0 tool_calls=0 db_calls=6 db_ms=48.2 stages=telegram_update:1.8:ok,semaphore_wait:0.3:ok,config_load:12.4:ok,telegram_context:41.6:ok(messages=10),ai_history_restore:26.7:ok(depth=1,count=50),context_build:1.2:ok(depth=1),prompt_build:8.9:ok(depth=1),provider_request:1498.3:ok(depth=1,attempt=1,call=primary),conversation_update:0.6:ok(depth=1),ai_engine:1536.9:ok,telegram_delivery:26.8:ok(chunks=1)

## 12. Username state minute-traffic optimization (2027-01-01)

### 12.1 Base and scope

- Base commit: `90a05418aa3811bfd6056841a26554de46993f3f` (`main` and
  `origin/main` matched; tracked worktree clean; existing stashes preserved).
- During the push, `origin/main` had advanced to
  `b41b67d7bb8b9d80f93c8ba5921981c8197d4c22` with upstream P1 optimizations
  (including a separate `bio_state` cache) and other commits. That history was
  merged forward-only into `main`; no reset, rebase, force-push or history
  rewrite was used. The only merge conflict was `IMPLEMENTATION_REPORT.md`
  (kept upstream's report and appended this section). Upstream
  `tests/test_bio_state_cache.py` still asserted that `username_state` is not
  cached; that stale expectation was updated to expect the intentional
  username cache.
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
- `tests/test_bio_state_cache.py`: updated the upstream assertion that
  `username_state` is never cached because the new requirement makes the
  bounded username cache intentional; its autouse fixture now resets that
  cache too.

### 12.3 Tests and results

- Focused new suite: `python3 -m pytest -q tests/test_username_state_traffic.py`
  -> **12 passed**.
- Focused related suites (`test_username_state_traffic.py`,
  `test_bio_state_cache.py`, `test_15_bio_username.py`,
  `test_profile_scheduler_inactive.py`, `test_bio_guardian.py`,
  `test_51_execution27.py`, `test_ai_latency_instrumentation.py`) ->
  **82 passed, 23 skipped** (post-merge).
- Related regression suites (`test_tool_health_audit.py`,
  `test_supabase_bandwidth_hotspots.py`,
  `test_outbound_write_minimization.py`, `test_model_maintenance.py`,
  `test_retrieve_owner_isolation.py`) -> **136 passed** (pre-merge; all also
  passed in the post-merge full run).
- Full tracked suite post-merge: `python3 -m pytest -q` -> **9,170 passed,
  27 skipped, 1 failed**. Pre-merge it was **9,069 passed, 27 skipped,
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
