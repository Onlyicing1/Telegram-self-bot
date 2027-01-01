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
