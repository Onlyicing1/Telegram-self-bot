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

## 13. Membership-aware `ai_task_occurrences` cache invalidation (2027-01-01)

### 13.1 Base, scope and mutation-path review

- Base commit: `bf33687038e2cdadef189e5e10c126cba3faf45f` (`main`; tracked
  worktree clean before this change). Scope is the retry-hint cache and the
  waiting-answer negative cache in `backend/ai/database/task_repository.py`
  only. No database schema, SQL, index, RPC, Supabase production, Render,
  environment, deployment, `DATABASE_ARCHITECTURE.md`, scheduler, executor or
  background-loop change was made.
- The production P1 totals quoted in the request (324 `retry_hint` GETs,
  163 `retry_due_or_lookup` GETs, 10 `waiting_answer` GETs, 1
  `recoverable_status_in` GET, 1,147 PATCHes filtered by `status=running` and
  167 filtered by `status=claimed`) were treated as endpoint totals, not as
  proof that every PATCH was a self-transition. The repository mutation paths
  were inspected:
  - `_occurrence_transition_write` filters on the caller's `current_status`.
    With `status=running` this covers both multi-action `_persist_runs`
    running-to-running checkpoints and real exits (`succeeded`, `failed`,
    `cancelled`, `interrupted`) and real entries (`retry_pending`,
    `waiting_answer`). Multi-action checkpoints remain unchanged.
  - `claim_occurrence` filters on the prior status (`claimed`,
    `retry_pending` or `interrupted`). A PATCH filtered by `status=claimed`
    is a claimed-to-running claim and changes neither queue's membership.
    `transition_occurrence` can also move claimed to interrupted; neither
    queue changes there either.
  - Production `create_occurrence` callers (scheduler due processing,
    prepare-ahead and the event dispatcher) create `claimed` occurrences.
  - `resume_waiting_for_answer` moves `waiting_answer` to `retry_pending` and
    therefore changes both queues.
  - `delete_task` removes all of a task's occurrences before the task row;
    the repository does not read those rows' statuses, so both caches must be
    invalidated. Existing deletion paths keep that requirement; if the
    occurrence delete succeeded but the task delete then failed and the
    fallback did not delete the task, both occurrence caches are still
    invalidated.

### 13.2 Exact behavior changes

- Retry-hint cache (`_retry_hint_cache`): invalidated only when an occurrence
  enters `retry_pending`, leaves `retry_pending`, or changes `retry_at` while
  remaining `retry_pending`. `retry_at` values are compared after timestamp
  normalization, so an equivalent datetime/ISO string is not a change.
- Waiting-answer negative cache (`_waiting_answer_empty_until`): invalidated
  only when an occurrence enters or leaves `waiting_answer`. A
  `waiting_answer` self-transition does not invalidate it.
- `create_occurrence`: invalidates only the cache matching the created
  record's actual status (`retry_pending` or `waiting_answer`); a `claimed`
  creation invalidates neither. The duplicate-key path returns the existing
  row without invalidation because it creates no membership change.
- `claim_occurrence`: invalidates the retry cache only when the claimed row
  leaves `retry_pending`; a claimed or interrupted claim invalidates neither.
  A CAS that returns no row does not invalidate.
- `transition_occurrence`: compares old and new status. Running-to-running
  checkpoints, terminal transitions, and retry-pending self-transitions with
  an unchanged `retry_at` invalidate neither cache. Entering or leaving
  `retry_pending` (or changing `retry_at` while parked) invalidates only the
  retry cache; entering or leaving `waiting_answer` invalidates only the
  waiting cache. A CAS that returns no row does not invalidate.
- `resume_waiting_for_answer`: successful CAS invalidates both caches (leaves
  `waiting_answer`, enters `retry_pending`); a duplicate/racing CAS that
  returns no row invalidates neither.
- `delete_task`: both occurrence caches are invalidated because its bulk
  occurrence deletion does not inspect statuses; the invalidations now bump
  separate counters.
- Failed/degraded behavior is preserved: failed reads never populate a cache;
  failed validation and stale CAS writes do not invalidate; when a durable
  write raises and the existing fallback path runs, the requested membership
  transition determines which cache is invalidated (the affected cache for a
  membership-changing write, neither for a non-membership write), and the
  existing degrade/fallback return behavior is unchanged.
- Separate per-owner generation maps (`_retry_hint_generation` and
  `_waiting_answer_generation`, each with its own sequence and bounded to the
  existing 32-owner cap) protect in-flight fills independently. Invalidating
  the retry cache no longer discards an in-flight waiting-answer fill and
  vice versa. Cache TTLs remain 300 seconds, only healthy durable answers are
  cached, authoritative queries and CAS guards are unchanged.

### 13.3 Tests and deterministic comparison

- Added `tests/test_occurrence_cache_invalidation.py` with 17 focused
  regression tests covering:
  - claimed creation, claimed claims and running-to-running/terminal
    transitions with no invalidation;
  - retry pending entry, unchanged `retry_at`, changed `retry_at` and exit;
  - `waiting_answer` entry and self-transition;
  - create, claim and transition paths affecting only one cache;
  - resume (both caches and duplicate CAS no-op) and delete (durable and
    fallback, plus stale delete no-op);
  - failed reads, failed writes, validation failures, stale CAS and
    non-membership failed writes;
  - concurrent retry/waiting fills, cross-cache in-flight survival and
    same-cache stale-fill rejection;
  - the due-retry authoritative query invalidating only the retry hint.
- Focused command:
  `python3 -m pytest -q tests/test_occurrence_cache_invalidation.py tests/test_p1_bandwidth_optimizations.py tests/test_task_occurrence_retry_query.py tests/test_task_durable_answer.py tests/test_task_next_run_hint_cache.py tests/test_task_event_negative_cache.py`
  -> **98 passed**.
- Full tracked suite: `python3 -m pytest -q` -> **9,187 passed, 27 skipped,
  1 failed**. The failure is the known pre-existing date-sensitive
  `tests/test_memory_repository_supabase.py::test_query_parses_expires_at_and_metadata`
  (row expires at `2027-01-01T00:00:00+00:00` at the current date); the same
  baseline failure was verified earlier at commit `90a0541` and documented in
  §12.3. All new and related suites passed.
- `python3 -m compileall -q backend tests/test_occurrence_cache_invalidation.py`
  and `git diff --check` passed.
- Deterministic local instrumentation ran the same 12-mutation sequence
  (claimed create, claimed claim, running checkpoint, retry entry, unchanged
  retry self-transition, retry time change, retry exit claim, waiting entry,
  resume, retry claim, terminal transition, delete) against the pre-change
  `HEAD` module and the new module using the in-memory Supabase query fake:
  - Before: **12 retry-hint invalidations, 12 waiting-answer invalidations,
    12 shared-generation bumps** (every mutation invalidated both caches).
  - After: **6 retry-hint invalidations, 3 waiting-answer invalidations, 0
    shared-generation bumps** (9 separate generation bumps in total).
  This is a deterministic fixture result only; it is not a production traffic
  measurement.

### 13.4 Limitations and delivery

- Both caches remain process-local, owner-scoped, bounded and valid for up to
  300 seconds for changes made outside this process; write-through
  invalidation only covers mutations routed through this repository instance.
- `delete_task` conservatively invalidates both caches because it does not
  read deleted occurrence statuses; `create_occurrence` duplicate-key
  detection and stale CAS writes are no-ops and do not invalidate.
- No production bandwidth savings are claimed. Post-deployment endpoint
  totals are required to measure the actual reduction in retry-hint and
  waiting-answer reads and cross-cache refreshes.
- Committed on the established branch and pushed with the forward-only Git
  workflow; remote commit, `origin/main` ancestry and clean tracked worktree
  were verified after the push (final delivery output).

## 14. Persistent provider-level 429 recovery backoff (2027-01-01)

### 14.1 Base, scope and root cause

- Base: `origin/main` `26fd44da97fbabbe4ee8173e93330a21a934229b` (clean linked worktree; primary dirty tree preserved).
- Scope: only provider-level HTTP 429 failures recorded by Model Maintenance,
  either by provider discovery/model refresh or by a provider-wide
  `RATE_LIMITED` model-test result. Model-scoped 429 waits and retry behavior
  are unchanged.
- Root cause: maintenance stored a short/Retry-After provider block while
  `ProviderManager` applied its fixed `quarantine_seconds` (600s) after the
  failure threshold. Once that quarantine expired, Recovery retried, received
  another 429 and entered the same fixed 600s quarantine again. ProviderManager
  health is process-local, so restarts could also forget the remaining wait.

### 14.2 Behavior changes

- Consecutive provider-level 429 failures now use a persisted exponential
  backoff sequence: **10, 20, 40, 80, 160 minutes, then capped at 6 hours**.
  The streak and next eligible time are stored on the existing
  `provider_blocks[provider]` entry as `rate_limit_streak` and `until`;
  `"recorded_at"`, `"reason"` and the kind remain compatible.
- `Retry-After` (numeric or HTTP-date, already parsed by discovery) is a lower
  bound: the wait is `max(backoff, retry_after)`. The service never retries
  before the persisted `until`.
- The block gates both automatic recovery and manual maintenance attempts.
  A restart reloads the block, keeps the streak and re-applies the remaining
  minimum wait to `ProviderManager` through the existing health tracker.
- The streak is not reset by a successful probe alone, a successful refresh
  alone, a successful model test, or a non-429 failure. A successful verified
  provider probe marks `probe_verified_at`; only a following successful model
  refresh clears the block and resets the streak. A changed credential/base
  URL fingerprint also clears the block as a justified configuration change.
  Non-429 failures preserve the accumulated streak while keeping their
  existing auth/quota/temporary block behavior and waits.
- `ProviderManager` keeps its existing failure streaks, quarantine thresholds,
  model-level state and runtime behavior. The only integration is an optional
  `minimum_wait_seconds` floor applied after a provider-wide maintenance 429
  and a public `enforce_provider_backoff` rehydration path used on load. This
  avoids the 300s cooldown cap and the fixed 600s quarantine hiding a longer
  persisted backoff.
- Existing `/models` probe-429 caching is preserved: a confirmed probe 429 is
  consumed by the immediately following refresh so no duplicate `/models`
  request is sent; the cached result still feeds the streak/backoff decision.

### 14.3 Changed files

- `backend/ai/model_maintenance.py`: backoff constants/helpers, persisted
  streak/until on provider blocks, credential/config reset, probe+refresh
  reset gate, 429 streak preservation across non-429 writes, restart
  rehydration, and PM minimum-wait integration calls.
- `backend/ai/providers/manager/health.py`: uncapped
  `enforce_provider_wait` deadline extension.
- `backend/ai/providers/manager/manager.py`: `minimum_wait_seconds` option on
  maintenance failure recording and `enforce_provider_backoff` rehydration
  method.
- `tests/test_model_maintenance.py`: focused coverage for the exact sequence
  and 6h cap, restart persistence, `Retry-After` lower bound, probe+refresh
  reset, credential-change reset, legacy state compatibility, 403 auth
  behavior, billing/temporary non-429 behavior, and probe-cache deduplication.
- `IMPLEMENTATION_REPORT.md`: this section.

### 14.4 Validation

- Focused: `tests/test_model_maintenance.py` -> **69 passed**.
- Related: `tests/test_model_maintenance.py tests/test_outbound_write_minimization.py tests/test_23_provider_mesh.py tests/test_dynamic_model_fallback.py tests/test_17_providers.py tests/test_model_candidate_pool.py` -> **197 passed**.
- Full suite (`tests/`): **9,192 passed, 27 skipped, 1 failed**. The failure is
  the known pre-existing date-sensitive
  `tests/test_memory_repository_supabase.py::test_query_parses_expires_at_and_metadata`
  (fixture row expires at `2027-01-01T00:00:00+00:00` at the current date),
  verified standalone and unrelated to this change.
- `python3 -m compileall -q backend tests` and `git diff --check` passed.

### 14.5 Limitations and delivery

- This is a code and deterministic-test verification; no live Render/Supabase
  or provider traffic measurement was run, so no production reduction is
  claimed.
- Delivery uses the established forward-only Git workflow; final commit,
  push status, ancestry and clean-worktree checks are reported in the final
  delivery message.

## 15. AI chat interaction request write-volume optimization (2027-01-01)

### 15.1 Base and scope

- Base commit: `b8a3eedde99d45c5daba6920535b529d7ca2c6aa` (`origin/main`).
- Scope: Replace-mode `ai_chat_interaction_requests:v1` writes in
  `backend/ai/chat_interaction.py` only. No schema, migration, RPC,
  `DATABASE_ARCHITECTURE.md`, Render/deployment, retention-policy or unrelated
  `bot_settings` document change was made.

### 15.2 Checkpoint safety proof

Normal Replace completion now performs four full-document writes:

1. **`registered`** — kept. It must be durable before the Helper inline panel
   is sent, because the panel carries callback data bound to the request id and
   the original message must stay untouched if registration fails.
2. **`helper_sent`** — kept. It must be durable before the original message is
   deleted; it stores the Helper chat/message coordinates and captured inline
   message id used by callbacks and edits. If it fails, the panel is removed and
   the original message is kept.
3. **`delivering`** — kept. It persists the complete answer text, rendered
   chunks, sources and capabilities before the final inline edit. An edit
   failure, cancellation or process interruption therefore keeps the answer in
   the registry for recovery. It now also persists `original_deleted` on this
   required checkpoint, and the later success/failure writes include the same
   answer fields so a transient failure of this write cannot drop the answer.
4. **`completed`** (or **`failed`**) — kept. It records the confirmed final
   panel edit, final message id and terminal status used by pruning/retention.
   If this write fails, the durable `delivering` record still holds the answer
   and Helper coordinates, and callbacks can still view/dismiss the response.

The removed write was the post-delete **`running`** write. It only repeated the
helper coordinates already persisted by `helper_sent` and added
`original_deleted=True` plus `status="running"`. `original_deleted` has no
reader or decision path: it is carried into delivery/finish records only;
`status` is read only by pruning (where `helper_sent`, `running` and
`delivering` are all active) and tests. The handle keeps the immediate
`original_deleted` value for later persistence. A crash after the original is
removed and before delivery leaves the durable `helper_sent` record with the
full prompt, Helper coordinates and inline id; callbacks/dismiss still validate
through `helper_message_ids`. The deletion flag becomes durable at the next
checkpoint. No lock, CAS, write path, retry behavior, Telegram edit/delete
behavior or user-visible flow changed.

### 15.3 Deterministic before/after measurement

The same fixture (99 historical terminal records + one Replace interaction,
final document 292,667 bytes) was run with the committed test harness against
baseline `b8a3eed` and this change. These are deterministic in-memory fixture
numbers, not production traffic:

| Version | Writes | Status sequence | Request-body bytes |
|---|---:|---|---:|
| Before | 5 | `registered, helper_sent, running, delivering, completed` | 1,456,284 |
| After | 4 | `registered, helper_sent, delivering, completed` | 1,165,938 |

Per-write byte counts: before `[290276, 290351, 290346, 292644, 292667]`;
after `[290276, 290351, 292644, 292667]`. The fixture shows one fewer
full-document write and **290,346 fewer bytes per normal interaction**
(19.94% fewer write bytes for these writes).

Production projection only (not measured): the supplied 24-hour evidence is
10 full-document POSTs totaling 2,664,824 bytes for 2 interactions, an average
of 266,482.4 bytes per POST. Removing one POST per interaction projects 8 POSTs
for those 2 interactions and about 532,965 fewer bytes (20% of that observed
amount). Post-deployment endpoint metrics are required to confirm actual
production savings.

### 15.4 Changed files

- `backend/ai/chat_interaction.py`: removed the redundant post-delete
  `running` document write; kept `original_deleted` in the handle and persisted
  it at the next required checkpoint; shared answer fields across the pre-edit
  and final status writes so a transient pre-edit write failure cannot lose the
  answer.
- `tests/test_chat_interaction_write_volume.py`: new focused regression suite
  for normal completion and exact write/byte counts, write failure at every
  remaining transition, original-delete failure, final edit failure,
  interruption/cancellation recovery, restart reload, duplicate dismiss,
  finish-silent, and concurrent document updates.
- `tests/test_chat_interaction_modes.py`: updated the post-handoff expectation
  to the deferred `original_deleted` checkpoint.
- `IMPLEMENTATION_REPORT.md`: this section.

### 15.5 Validation

- Focused new suite: `tests/test_chat_interaction_write_volume.py` ->
  **12 passed**.
- Related suites (`test_chat_interaction_write_volume.py`,
  `test_chat_interaction_modes.py`, `test_outbound_write_minimization.py`,
  `test_supabase_bandwidth_hotspots.py`,
  `test_auto_delete_mode_and_interactions.py`) -> **135 passed**.
- Full suite (`tests/`): **9,204 passed, 27 skipped, 1 failed in 202.09s**.
  The single failure is the known pre-existing date-sensitive
  `tests/test_memory_repository_supabase.py::test_query_parses_expires_at_and_metadata`
  (fixture row expires at `2027-01-01T00:00:00+00:00` at the current date).
- `python3 -m compileall -q backend tests` passed and `git diff --check`
  passed.

### 15.6 Limitations and delivery

- This was verified with deterministic in-memory document stores only; no
  live Supabase/Render traffic was measured and no production savings are
  claimed.
- Delivery uses the established forward-only Git workflow; final commit,
  push status, remote ancestry and clean-worktree checks are reported in the
  final delivery message.

## 16. AI interaction request retention policy replacement (2027-01-01)

### 16.1 Base and verified root cause

- Base: clean local `main` at `0037863`, fast-forwarded to the latest
  `origin/main` `4299dc83f8f862574b4bdc39fc3271ec3d430f28` before editing.
- `backend/ai/chat_interaction.py` kept up to 100 interaction records in the
  single `ai_chat_interaction_requests:v1` JSON document. Its `_prune()` kept
  terminal records (`completed`, `failed`, `closed`) as recent history, with
  full prompts and response payloads, until the 100-record cap displaced them.
- Every lifecycle checkpoint (`register_request`, `helper_sent`, `delivering`,
  terminal update, follow-up update, close) rewrote the complete document.
  With 99 historical completed records, every Replace write serialized the
  entire history again. This is the verified write-amplification cause:
  unchanged historical records were resent on every transition of an
  unrelated request.
- The previously added lossless alias compaction helped the size of one
  record, but did not remove terminal history, bound failure count or payload
  size, or reduce the number of full-document checkpoints.

### 16.2 Policy and implementation changes

- Active statuses (`registered`, `edit_ready`, `helper_sent`, `running`,
  `delivering`, and unknown future statuses) are never pruned. Their full
  bounded state remains durable for restart recovery.
- `completed` history is bounded to the single latest interaction so the
  visible response's Sources / Continue Search / Answer Is Wrong / Chat mode /
  Dismiss controls keep working. Older completed records are deleted on the
  next write.
- `closed` records are deleted from storage immediately. A bounded in-memory
  tombstone (32 entries, not persisted, minimum fields only) preserves
  idempotent duplicate Dismiss and the existing closed-follow-up notice during
  the running process. After restart a deleted record uses the existing
  "no longer available" path.
- `failed` records are bounded to `MAX_FAILURE_SUMMARIES = 10` newest summaries.
  Each stored summary is compacted to diagnostic/recovery fields only, with
  bounded text (`FAILURE_PROMPT_LIMIT = 512`, `FAILURE_RESPONSE_LIMIT = 2048`,
  `FAILURE_COMPANION_LIMIT = 512`), at most four sources, and a serialized
  byte ceiling `MAX_FAILURE_SUMMARY_BYTES = 4096` enforced for both storage and
  reloaded in-memory summaries. Legacy oversized failures and excess terminal
  history are normalized on load without a write; the next legitimate write
  persists the compact document.
- Replace registration now uses an in-memory pending record visible to the
  inline builder and makes one durable handoff write after the panel exists
  and before the original message is deleted. The redundant persisted
  `registered` checkpoint is removed: normal completion is now three writes
  (`helper_sent`, `delivering`, `completed`). If the handoff write fails, the
  panel is deleted, the original message stays, and only a compact failure
  summary is attempted. The answer-bearing `delivering` checkpoint remains
  before the final edit, and the completion/failure checkpoint remains after
  it, preserving interrupted-edit and restart recovery.
- Existing lock, cache, atomic write, callback validation, owner/chat/message
  binding, retry and idempotency behavior are preserved. No new scheduler,
  executor, client, update loop, schema, migration, SQL or production data
  change was added. `DATABASE_ARCHITECTURE.md` was not modified.

### 16.3 Deterministic before/after measurements

These are offline fixture results using the real module and an in-memory document
store (`len(document.encode("utf-8"))` per write), not production traffic and
not a wire capture. The old-policy values in the test are computed with the
legacy 100-record terminal retention and four Replace checkpoints over the
same records.

| Scenario | Old policy | New policy | Reduction |
|---|---:|---:|---:|
| Replace with 99 historical completed records and a 1,800-char answer | 4 writes, 1,165,910 B | 3 writes, 12,817 B (`3,711 + 6,004 + 3,102`) | 25% fewer writes, 98.9% fewer bytes |
| 12 sequential Replace interactions (no history seed, ~900-char answers) | 48 writes, 582,556 B | 36 writes, 100,558 B | 25% fewer writes, 82.7% fewer bytes |
| Final document with one completed record | retained history grew with every request | 3,102 B, one completed record | terminal history removed |

Failure summaries are bounded to 10 records and each stays at or below 4,096
serialized bytes; active records are excluded from both limits.

### 16.4 Changed files

- `backend/ai/chat_interaction.py`: retention policy, failure summary bounds,
  closed tombstones, pending single-handoff Replace registration, policy-aware
  normalization/storage.
- `tests/test_chat_interaction_retention.py`: new 10-test regression suite
  covering active survival and restart recovery, completed/closed deletion,
  the 10-failure cap, failure size bounds, concurrent updates, retry and
  interrupted-edit recovery, repeated lifecycle bounds, unchanged request
  functionality, and deterministic write-count/byte comparisons.
- `tests/test_chat_interaction_modes.py`: updated Replace checkpoint ordering
  and write-failure expectations for the single handoff write.
- `tests/test_chat_interaction_write_volume.py`: updated normal Replace writes
  from four to three, status sequences, and history-pruning expectations.
- `IMPLEMENTATION_REPORT.md`: this section.

### 16.5 Validation

- New retention suite: **10 passed**.
- Interaction and bandwidth-focused suites (`test_chat_interaction_retention.py`,
  `test_chat_interaction_modes.py`, `test_chat_interaction_write_volume.py`,
  `test_auto_delete_mode_and_interactions.py`,
  `test_outbound_write_minimization.py`,
  `test_supabase_bandwidth_hotspots.py`): **145 passed**.
- Full suite: **9,214 passed, 27 skipped, 1 failed** in 208.95 s. The single
  failure is the pre-existing date-sensitive
  `tests/test_memory_repository_supabase.py::test_query_parses_expires_at_and_metadata`
  (fixture row expires at `2027-01-01T00:00:00+00:00`); it is unrelated to the
  interaction registry and was already reported in section 15.
- `python3 -m compileall -q backend tests` and `git diff --check` results are
  recorded in the delivery message.

### 16.6 Limitations and production measurement gap

- No Render deployment, Supabase request telemetry, or production database
  mutation was performed. The deterministic fixtures prove the policy and
  payload/count reduction in source, not production traffic.
- The 1 MB/day desired target and 1.5 MB/day warning threshold are not claimed
  as achieved. Confirmation requires post-deployment Render hourly windows and
  Supabase request logs (`bot_settings` PATCH count and request-body bytes over
  comparable windows). No privacy-sensitive logging or request contents were
  added.
