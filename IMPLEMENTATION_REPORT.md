# Implementation report — Test Modules snapshot storage compaction (2026-12-30)

## 1. Status, baseline and stage

**Completed stage:** source-verified investigation and smallest safe storage
compaction for the persisted Test Modules snapshot `ai_test_snapshot:v1`,
requested on 2026-12-30.

**Repository state at start:** `Onlyicing1/Telegram-self-bot`, branch `main`.

- `origin/main` and local `main` were aligned to
  `36e3114cb494be008b24c374b4f817ae8bab6591`
  (`fix: compact maintenance snapshots and attribute Telegram egress`) after
  fast-forwarding clean local `main` from its verified ancestor
  `b2da0822a52a36d2a35dcfb557ecdcccd4a44988`.
- Existing stash entry `stash@{0}` and all existing work were preserved.
- The maintenance snapshot compaction and Telethon RPC attribution changes in
  `36e3114` were not repeated or undone.

**Next stage:** commit/push verification (handled at the end of this task) and
separately deployment plus live production measurement of the
`ai_test_snapshot:v1` write body and the `POST /bot_settings` key. No
deployment, production account access, production read/write or bandwidth
claim is made here.

## 2. Verified root cause

`backend/ai/test_snapshot.py` stores one bounded JSON document in the existing
`bot_settings` key `ai_test_snapshot:v1`. Both complete write paths —
`backend/bot/handlers/ai_test_progress.py::_persist_test_snapshot` (panel
streaming run) and `backend/ai/model_maintenance.py::_store_test_payload`
(maintenance `model_testing` / `combined`) — called `build_snapshot` and
`save_snapshot` once per changed complete result. The persisted document
contained redundant data that is already reconstructable:

- every result/historical row repeated its provider's `display_name` and
  `icon`, which are stored in the same document's `providers` list;
- every row serialized null defaults (`error`, `latency_s`, `http_status`,
  `retry_after`, `error_type`, `provider_code`, `finish_reason`, `tested_at`)
  and `is_free: false`;
- historical rows repeated `historical: true`;
- provider and model rows serialized their normalized defaults;
- `last_completed_at` was already correctly kept in the no-op signature; only
  `created_at` was ignored.

The known production snapshot was approximately 15.2 KB. A ~31.7 KB
`POST /bot_settings` was observed shortly after `MODEL_TEST_COMPLETE`, but
production logs do not expose the `bot_settings.key`, so that request is **not
proven** to be the test snapshot. The separate `ai_model_maintenance:v1`
runtime document is another write on the same path and cannot be distinguished
from the supplied logs. No production attribution of the 31.7 KB request is
claimed.

## 3. Exact files changed

| File | Change |
|---|---|
| `backend/ai/test_snapshot.py` | Added `COMPACT_STORAGE_FORMAT = "compact-v1"`, storage-only `_compact_document` / provider, model and result encoders, and `_decode_compact_document` reconstruction. `_fitted` now compacts before producing the bounded payload while leaving the input snapshot and live results untouched. `_validated` accepts both compact documents and legacy full documents; unknown storage formats are rejected as malformed. No schema, key, SQL, RPC or external contract changed. |
| `tests/test_model_tester_snapshot.py` | Added focused regressions for exact compact save/load round trip, shorter persisted bytes, legacy full-snapshot compatibility, NOT_TESTED catalog metadata, historical cached rendering, fresh `last_completed_at` write and no-op repeat, no-op only on genuinely unchanged persisted content, unchanged live results, and write-count tracking in the in-memory store. |
| `tests/test_outbound_write_minimization.py` | Added a measured snapshot compaction test asserting smaller document and wrapped request-body sizes, exact load round trip, one write for changed compact content and zero writes for an identical repeat. Existing repeated-snapshot test remains valid. |
| `INVESTIGATION.md` | Replaced in full with the latest verified baseline, source trace, consumers, redundancy proof, offline fixture measurements, write counts, safety boundaries and production attribution limits. |
| `IMPLEMENTATION_REPORT.md` | Replaced in full with this actual implementation state. |

No other production source file was changed. `ROADMAP.md` was not changed
because this task did not request a roadmap update and no stage was skipped or
renamed.

## 4. Optimization and why it is safe

### 4.1 Storage-only compact encoding

The in-memory snapshot returned by `build_snapshot` keeps the exact existing
shape. `save_snapshot` -> `_fitted` writes a compact JSON document with
`storage_format: "compact-v1"`:

- `providers` rows omit values equal to `normalize_providers` defaults.
- `models` rows omit `name == id`, `context_length == 0` and `is_free == false`.
- `results` / `historical` rows omit:
  - `display_name` when it equals the provider's persisted `display_name`;
  - `icon` when it equals the provider's persisted `icon`;
  - every nullable field whose value is `None`;
  - `is_free` when false;
  - the redundant `historical` flag (the containing list implies it).
- A non-default display-name/icon override is persisted verbatim, so rows that
  genuinely differ from provider metadata are restored exactly.

On load, `_decode_compact_document` restores missing display-name/icon from the
normalized provider list, then the existing `normalize_providers`,
`normalize_models`, `normalize_results` and `_validated` checks produce exactly
the same full normalized snapshot shape as before. The round-trip test asserts
`loaded.snapshot == built` on a rich fixture with failures, overrides,
NOT_TESTED catalog rows and historical rows.

Legacy documents without `storage_format` continue through the original
validation path unchanged; a legacy row missing `display_name`/`icon` still
gets the previous provider-id/empty-icon defaults. Partial runs,
cancellation, failed writes, `last_completed_at` freshness, the process-local
no-op signature (ignoring only `created_at`), 512 KB bound, result truncation
and redaction behavior are preserved.

### 4.2 Preserved contracts

- `snapshot_to_payload` still exposes cached results, historical results,
  providers, models, summary, counts and provenance.
- Cached rendering, usable-model pagination, All Results diagnostics,
  NOT_TESTED reconciliation and historical labels behave as before.
- `proven_usable_candidates` still ignores cached results; live tester results
  and candidate-feed behavior are untouched.
- Provider secrets, environment variable names and provider endpoints remain
  excluded; errors remain sanitized and bounded.
- No second database client, scheduler, executor, Telegram client or update
  loop was added. No `DATABASE_ARCHITECTURE.md`, Render setting, SQL,
  migration or production data change was made.

## 5. Before/after bytes and write counts (offline fixtures)

Wrapped body bytes use the existing request-body shape
`{"key":"ai_test_snapshot:v1","value":"<document>","value_type":"str"}` with
compact JSON separators. These are synthetic fixture measurements, not live
Render/Supabase captures.

| Fixture | Results | Legacy doc bytes | Compact doc bytes | Reduction | Legacy wrapped bytes | Compact wrapped bytes |
|---|---:|---:|---:|---:|---:|---:|
| 140-model outbound fixture (`tests/test_outbound_write_minimization.py::_snapshot_payload`) | 140 | 53,132 | 36,045 | 31.8% | 61,838 | 41,807 |
| 65-result fixture (`tests/test_model_tester_results.py::_payload`) | 65 | 25,763 | 11,501 | 55.1% | 29,720 | 13,349 |
| 40-model outbound fixture subset | 40 | 15,726 | 10,839 | 31.1% | 18,332 | 12,601 |
| Production-like 40-model mixed-status fixture (2 providers, failures, free flags) | 41 | 17,589 | 11,942 | 32.1% | 20,264 | 13,693 |

Observed/tested write counts per execution path:

| Path | Snapshot reads | Snapshot writes |
|---|---:|---:|
| Panel streaming complete run, changed persisted content | 0 | 1 |
| Panel streaming complete run, identical persisted content (only `created_at` differs) | 0 | 0 |
| Maintenance `model_testing` complete run, changed persisted content | 0 | 1 |
| Partial run | 0 | 0 (previous complete snapshot preserved) |
| Cancellation | 0 | 0 (previous complete snapshot preserved) |
| Failed durable write | 0 | 0 landed; previous snapshot preserved |
| Cold Test Modules open | 1 | 0 |
| Warm open, pagination, All Results details | 0 | 0 |

`last_completed_at` is retained in both the persisted document and the no-op
signature. A new successful test with a new timestamp writes once and renders
the fresh timestamp; an identical repeat writes zero times.

The maintenance runtime document (`ai_model_maintenance:v1`) remains a
separate key and can still receive its own single changed-state write. The
supplied production logs do not expose keys, so the observed ~31.7 KB
`POST /bot_settings` cannot be attributed to this snapshot or to maintenance
without runtime key/payload evidence.

## 6. Checks run and results

All commands were run offline with the repository's existing dependencies.

- Focused snapshot/Test Modules and outbound-write suites:
  `python3 -m pytest tests/test_model_tester_snapshot.py tests/test_model_tester_results.py tests/test_outbound_write_minimization.py tests/test_test_modules_grid.py tests/test_test_modules_details_callback.py tests/test_editor_fallback_catalog_regressions.py -q -s`
  → **108 passed**, including printed measured output:
  `SNAPSHOT compact_doc_before=53132 after=36045 wrapped_before=61838 wrapped_after=41807 writes=1 repeat_writes=0`.
- Full suite: `python3 -m pytest -q`
  → **9,089 passed, 27 skipped, 5 warnings in 203.27 s** (exit 0).
- `python3 -m compileall -q backend tests` → pass (exit 0).
- `git diff --check` → pass (exit 0).

Documentation-only report edits do not change runtime behavior. The preserved
`AI_LATENCY_TRACE` documentation contract line below is kept unchanged so the
existing latency-report test continues to verify it.

## 7. Remaining production gaps

1. The production logs did not include the `bot_settings.key`; the ~31.7 KB
   `POST /bot_settings` after `MODEL_TEST_COMPLETE` is not proven to be
   `ai_test_snapshot:v1` and may come from another setting/maintenance key.
2. The ~15.2 KB live snapshot value is the supplied baseline, not a value read
   by this environment. All before/after byte figures are synthetic fixture
   measurements.
3. Deployment and live Render/Supabase measurement are required to verify
   actual production outbound-byte reduction. No production bandwidth decrease
   is claimed.

## Appendix — preserved latency trace example (unchanged)

AI_LATENCY_TRACE id=9f3a1c7d2e40 outcome=success total_ms=1619.8 stage_count=11 dropped=0 skipped=0 provider=gemini model=gemini-2.5-flash provider_calls=2 provider_retries=0 tool_calls=0 db_calls=6 db_ms=48.2 stages=telegram_update:1.8:ok,semaphore_wait:0.3:ok,config_load:12.4:ok,telegram_context:41.6:ok(messages=10),ai_history_restore:26.7:ok(depth=1,count=50),context_build:1.2:ok(depth=1),prompt_build:8.9:ok(depth=1),provider_request:1498.3:ok(depth=1,attempt=1,call=primary),conversation_update:0.6:ok(depth=1),ai_engine:1536.9:ok,telegram_delivery:26.8:ok(chunks=1)
