# Investigation — Test Modules snapshot `ai_test_snapshot:v1` outbound bandwidth (2026-12-30)

## 1. Scope, baseline and evidence limits

Repository: `Onlyicing1/Telegram-self-bot`, branch `main`.

Verified baseline on 2026-12-30:

- `origin/main` was `36e3114cb494be008b24c374b4f817ae8bab6591`
  (`fix: compact maintenance snapshots and attribute Telegram egress`).
- Local `main` was clean at `b2da0822a52a36d2a35dcfb557ecdcccd4a44988`,
  which is an ancestor of `36e3114cb494be008b24c374b4f817ae8bab6591`.
  Local `main` was fast-forwarded to `origin/main`; no work was discarded.
- The existing stash entry (`stash@{0}`) and all existing commits were left
  untouched.
- The recent maintenance snapshot compaction and Telethon RPC attribution
  work in `36e3114` was not repeated or undone.

No production Render, Supabase, live-log or production-metric access was used.
The known production facts supplied with the task are:

- The last read-only inspection showed the live `ai_test_snapshot:v1` document
  at approximately **15.2 KB**.
- A **~31.7 KB `POST /bot_settings`** was seen shortly after
  `MODEL_TEST_COMPLETE`. The production logs do not expose the `bot_settings`
  key of each request, so the association with `ai_test_snapshot:v1` is only a
  hypothesis and is **not proven**. The snapshot document itself was reported
  at ~15.2 KB, so the ~31.7 KB request is not established as this snapshot;
  the separate `ai_model_maintenance:v1` document or another setting key is a
  possible source that cannot be distinguished from the supplied logs.

All byte sizes and write counts below are **offline fixture / source results**,
not live production measurements. No production bandwidth decrease is
claimed.

## 2. Every path that builds, saves, loads or renders `ai_test_snapshot:v1`

`backend/ai/test_snapshot.py` owns the single durable document
`SNAPSHOT_KEY = "ai_test_snapshot:v1"` in the existing `bot_settings` table.
There is no new key, table, schema, migration, RPC or second storage path.

Writers:

1. **Panel streaming run** — `backend/bot/handlers/ai_test_progress.py::
   run_streaming_test` finishes `test_all_models_streaming`, then calls
   `_persist_test_snapshot(payload)`. That function:
   - sets `cached=False`;
   - skips persistence when `payload["partial"]` is true and reports
     `snapshot_saved=False`, `snapshot_skipped_partial=True`;
   - otherwise calls `test_snapshot.build_snapshot(payload)` and
     `test_snapshot.save_snapshot(snapshot)` (one write when semantic content
     changed);
   - stores the result in `backend.bot.handlers.ai._last_test_payload` and
     returns the payload with `snapshot_saved` and
     `snapshot_last_completed_at`.
   It then calls `model_maintenance.get_service().record_test_payload(
   payload, source="panel", persist_artifacts=False)`, which updates the
   separate maintenance runtime document but does **not** write the test
   snapshot again.
2. **Maintenance `model_testing` job** (manual or scheduled, and as part of the
   `combined` job) — `backend/ai/model_maintenance.py::_do_model_testing` calls
   `model_tester.test_all_models` and then `_store_test_payload(payload)`.
   `_store_test_payload` performs the same partial check and
   `build_snapshot` + `save_snapshot` call, once, then updates
   `ai_module._last_test_payload`. The maintenance job result itself is
   persisted separately in `ai_model_maintenance:v1`.

Durable write mechanics:

- `save_snapshot` serializes one JSON string and calls
  `db_client.settings_document_write(SNAPSHOT_KEY, payload)`.
- That reaches `backend/db/client.py::_bot_settings_put_sync`, which performs
  one atomic `bot_settings` upsert on Supabase (or the existing in-memory
  fallback). A failed write returns `False`; the previously stored document is
  untouched.
- `save_snapshot` keeps a process-local last successful write keyed by writer
  function and a semantic signature. `_snapshot_signature` parses the payload
  and removes only `created_at`; it deliberately **keeps**
  `last_completed_at`. Thus an identical snapshot rebuilt with a new
  `created_at` is a no-op, while a successful new test with a new
  `last_completed_at` writes once and keeps the cached UI timestamp fresh.

Readers/renderers:

- Cold `Test Modules` open (`backend/bot/handlers/ai.py::
  _ai_test_models_action`) reads the snapshot only when the in-memory
  `_last_test_payload` has no results. It calls
  `test_snapshot.load_snapshot()` -> `settings_document_state(SNAPSHOT_KEY)`,
  then `snapshot_to_payload(snapshot)` marks the payload and every result
  `cached=True`.
- Warm open, pagination (`_ai_test_page_action`) and All Results details
  (`_ai_test_details_action`) use `_last_test_payload` only: zero snapshot
  reads and zero writes.
- `_render_test_results` uses result `provider`, `model`, `display_name`,
  `is_free`, `cached`, `latency_s`, `status`; summary counters; snapshot
  provenance (`snapshot_last_completed_at`, `result_count`, `catalog_count`,
  `snapshot_complete`, `snapshot_partial`, `refresh_running`). Pagination is
  computed from the usable result list.
- `_ai_test_details_action` / `_test_detail_blocks` use result `provider`,
  `display_name`, `model`, `status`, `cached`, `latency_s`, plus failure
  diagnostics (`http_status`, `provider_code`, `provider_error_type`,
  `failure_origin`, `endpoint`, `operation`, `api_version`, `retry_after`,
  `provider_error_reasons`, `provider_error_message`, `error`). Historical
  rows are rendered from `historical_results` with the same cached label.
- `snapshot_to_payload` also exposes normalized `providers`, `models`,
  `summary`, counts and cached result views. These values are preserved by the
  storage encoding.
- `proven_usable_candidates` ignores every result with `cached=True`, so a
  loaded snapshot can never re-arm the production fallback pool. Live results
  returned by the tester remain unfiltered and unchanged.
- `last_completed_at` is displayed through `_snapshot_line` using
  `format_timestamp(payload["snapshot_last_completed_at"])`. It is preserved
  in the signature and in the compact document, so a successful new test never
  leaves an outdated cached timestamp.

## 3. What was redundant in the persisted document

The pre-change document stored the full normalized shape of every list:

- `providers`: each entry stored all fields, including normalized defaults
  (`icon=""`, `status=""`, `has_key=false`, `validated=false`,
  `default_model=""`, `capability_kind="chat"`).
- `models`: each entry stored `id`, `name`, `provider`, `context_length`,
  `is_free`; defaults (`name == id`, `context_length == 0`, `is_free=false`)
  were still serialized.
- `results` and `historical`: every row stored all 14 normalized fields,
  including:
  - `display_name` and `icon`, which usually repeat the provider's
    `display_name`/`icon` already stored in `providers`;
  - null fields (`error`, `latency_s`, `http_status`, `retry_after`,
    `error_type`, `provider_code`, `finish_reason`, `tested_at`) and
    `is_free=false`;
  - `historical=true` on every row of the historical list, which is already
    implied by the list itself.

The fields are reconstructable because the loader already normalizes through
`normalize_providers`, `normalize_models`, `normalize_result` and
`normalize_results`, and because provider display metadata is persisted in the
same document. A row that actually differs from its provider display name/icon
is stored explicitly as an override and restored verbatim.

No live payload or caller-visible result is changed by this storage encoding.
`build_snapshot` still returns the full normalized snapshot shape, and
`_persist_test_snapshot` / `_store_test_payload` still return the live payload
with its original result list. Only the persisted JSON representation is
compacted.

## 4. Measured offline evidence

Fixture measurements use the repository's representative synthetic payloads
and the existing wrapped request-body shape
`{"key":"ai_test_snapshot:v1","value":"<document>","value_type":"str"}` with
compact JSON separators (the same shape used by the existing
`bot_settings` fake). They are not production captures.

| Fixture | Results | Legacy document bytes | Compact document bytes | Reduction | Legacy wrapped body | Compact wrapped body |
|---|---:|---:|---:|---:|---:|---:|
| `tests/test_outbound_write_minimization.py::_snapshot_payload` (140 models) | 140 | 53,132 | 36,045 | 31.8% | 61,838 | 41,807 |
| `tests/test_model_tester_results.py::_payload` (65 results across 3 providers) | 65 | 25,763 | 11,501 | 55.1% | 29,720 | 13,349 |
| 40-model subset of the outbound fixture | 40 | 15,726 | 10,839 | 31.1% | 18,332 | 12,601 |
| Production-like 40-model mixed-status fixture (2 providers, failures, free flags) | 41 | 17,589 | 11,942 | 32.1% | 20,264 | 13,693 |

Write counts observed/source-traced per execution path:

| Path | Snapshot reads | Snapshot writes |
|---|---:|---:|
| Panel streaming complete run, changed semantic content | 0 | 1 |
| Panel streaming complete run, identical persisted content (only `created_at` differs) | 0 | 0 |
| Maintenance `model_testing` complete run, changed content | 0 | 1 |
| Partial panel/maintenance run | 0 | 0 (previous snapshot preserved) |
| Cancellation before completion | 0 | 0 (previous snapshot preserved) |
| Failed durable write | 0 | 0 landed; previous snapshot preserved |
| Cold Test Modules open | 1 | 0 |
| Warm open, pagination, All Results details | 0 | 0 |

The maintenance runtime document `ai_model_maintenance:v1` is a separate
`bot_settings` key; a maintenance `record_test_payload`/job result can perform
its own single runtime-document write when changed. It is not a second test
snapshot write. The supplied production log does not identify the key of the
~31.7 KB request, so no exact attribution of that request to this snapshot is
claimed.

## 5. Safety boundaries checked

- No changes to test execution, provider eligibility, model validation,
  cooldown, quarantine, retry, fallback, candidate feed, partial semantics or
  live result fields.
- `last_completed_at` remains in the persisted document and in the no-op
  signature; only `created_at` is ignored for the no-op comparison.
- Partial runs still never replace a complete snapshot.
- Cancellation and failed writes still leave the previous complete snapshot
  intact.
- Existing full-shape snapshots remain readable through the legacy validation
  path; compact snapshots carry an explicit `storage_format: "compact-v1"`
  marker.
- Provider secrets, environment variable names and endpoints remain excluded
  from the persisted document; error messages keep the existing redaction and
  bounds.
- No schema, SQL, migration, RPC, `DATABASE_ARCHITECTURE.md`, Render setting or
  production data access was changed or used.

## 6. Remaining production attribution gaps

1. The supplied production logs do not include the `bot_settings.key` for each
   PATCH/POST, so the ~31.7 KB request after `MODEL_TEST_COMPLETE` cannot be
   attributed to `ai_test_snapshot:v1` with source or log evidence.
2. No live Render/Supabase read of the current snapshot document was available
   in this environment; the ~15.2 KB value is the supplied baseline, and all
   before/after byte figures here are synthetic fixture measurements.
3. Actual production bandwidth reduction requires deployment and a live
   before/after measurement of the `ai_test_snapshot:v1` write body and the
   `POST /bot_settings` request key.
