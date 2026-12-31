# Investigation — P0 `bot_settings` write volume and payload size (2026-12-31)

## 1. Scope, baseline and evidence limits

Repository: `Onlyicing1/Telegram-self-bot`, branch `main`.

Verified baseline on 2026-12-31:

- Local `main` and `origin/main` were both
  `dcf44a2e1435be9765d3cf32c977513ca7dd6f79`
  (`perf: cache scheduler next-run hints with mutation invalidation`), with a
  clean working tree.
- The existing stash entry (`stash@{0}: pre-existing Appearance WIP preserved
  before merging origin/main 84c2b97`) and all Git history were left untouched.
- The five earlier `bot_settings` optimizations already in history
  (`732a6a1`, `90a0541`, `302532a`, `0037863`, `36e3114`, `95741ac`) were not
  repeated or undone.

No production Render, Supabase, live-log or production-metric access was used.
The supplied production evidence is:

- Approximately 123–131 `POST /bot_settings` requests in 24 hours.
- Approximately 1.69–2.55 MB total request-body bytes.
- One sample of 128 writes had median 16,236 bytes, P95 approximately 18,894
  bytes, maximum 23,622 bytes, and 102 writes over 10 KB.
- Previously observed stored values: `ai_chat_interaction_requests:v1`
  ~233 KB, `anti_edit_delete_archive_shard:0` ~75 KB,
  `anti_edit_delete_archive_shard:1` ~26 KB,
  `ai_model_maintenance_catalogs:v1` ~22 KB, `ai_model_maintenance:v1` ~13 KB.

The production logs do **not** include the `bot_settings.key` for each
request. Therefore the figures below are source-level and offline-fixture
results; production attribution per key is not claimed. All byte and write
counts are source/fixture measurements unless explicitly labelled as an
estimate.

## 2. `bot_settings` write mechanics

`backend/db/client.py::_bot_settings_put_sync` is the single write gate:

- `settings_document_write` / `_bot_settings_put_sync` serialize one key/value
  in the existing `bot_settings` table.
- `_bot_settings_known` is a process-local last-known-value cache populated by
  document reads and successful writes. If the exact value string is already
  known, the write is skipped and `True` is returned without a request.
- When supported, the write is an atomic `upsert` on `key` (one `POST`);
  otherwise it uses the legacy `UPDATE` path.
- A failed write removes the key from the known-value cache and returns
  `False`, so a retry is not suppressed and callers keep their previous
  persisted-state assumption.

This cache is process-local; cross-process correctness still relies on each
module's semantic signature and the atomic single-key upsert. No second
persistence layer, scheduler, executor or background loop is involved.

## 3. Source-traced write paths by key

### 3.1 `ai_chat_interaction_requests:v1` — `backend/ai/chat_interaction.py`

Single bounded document (`MAX_REQUESTS = 100`; active records are always kept,
terminal records are newest-first). Every state change rewrites the entire
bounded JSON document through `_render_document` → `_storage_record`.

Write paths and normal counts:

| Path | Writes | Trigger |
|---|---:|---|
| `register_request` | 1 | New request registration (also combines `edit_ready` initial fields) |
| `update_request` | 0 or 1 | Semantic comparison ignores only `updated_at`; identical fields are a zero-write no-op. Changed fields write one complete document. |
| `attach_edit_interaction` | 2 | One register/`edit_ready` before Helper send, one completion after send. A Helper-send failure adds one `failed/closed` update. |
| `begin_replace_request` | 3 on success | `register`, `helper_sent` handoff after inline identity, `running` after original deletion. Failed handoff adds cleanup and `failed` updates. |
| `_deliver_texts` | 2 on success | `delivering` persists the answer/chunks/sources/keyboard before the Telegram edit; final update records `completed` and message ids. Failure updates the persisted answer/status to failed. |
| Dismiss / close / follow-up callbacks | 0 or 1 each | Each callback calls `update_request` with changed fields; answer follow-up persists once and restores the previous answer on write refusal. `_remember_callback_inline_id` writes only when a Replace callback supplies a missing inline id. |

Normal-operation frequency: a successful Default/Edit response produces
2 writes; a successful Replace response produces 5 writes. Dismiss or a
follow-up callback adds one write when it changes the record. This is the
largest request-count path in normal chat activity. Its document body is
re-bounded by 100 records, but the supplied evidence observed a ~233 KB stored
value; if that value is current, any write would exceed the observed 23,622 B
maximum, which means either no interaction write occurred during that sample
window or the 233 KB value predates the previous alias compaction. This is not
resolved by the supplied logs.

### 3.2 `ai_model_maintenance:v1` — `backend/ai/model_maintenance.py`

Runtime document excludes catalogs before serialization. `_persist_locked`
compares `_state_signature()` (full runtime state including
`testing_policy.models`, excluding catalogs and `updated_at`) against the last
successful signature and only writes when the logical state changed. The
persisted signature is advanced only after a successful write, so a failed
write is retried.

Write paths:

- `update_job`: schedule, timezone or enabled toggle changes.
- `take_due`: scheduled/manual boundary advance before job work begins
  (crash-safety write; tests require the boundary to persist before execution).
- `execute_actions` / recovery execution: job result and `last_recovery`
  compaction plus state changes.
- Automatic model-testing gate: persists `last_automatic_sweep_at` before the
  sweep; manual testing records `last_manual_test_at`.
- `record_test_payload`: panel Test Modules payload recording.
- Provider health: `_record_health_success_locked` stores an `AVAILABLE` entry
  with `status`, `last_tested_at` and `expires_at = last_tested_at +
  MODEL_SUCCESS_TTL_SECONDS` (24 h) for each tested model; failures store
  `status`, `last_tested_at`, `retry_at` and `failures`.

Normal-operation frequency: with daily-equivalent schedules enabled,
`model_refresh` contributes roughly 2 writes/run (boundary + result),
`model_testing` roughly 3 (boundary + gate + result), `provider_update`
roughly 1–2, `combined` 2–3, and recovery runs add 2–3 each, bounded by the
existing cooldown/gate rules. These are source estimates, not measured
production rates. The stored `ai_model_maintenance:v1` value was ~13 KB; its
largest section is the per-provider/model `testing_policy.models` health map.
An offline fixture of 80 `AVAILABLE` entries serialized to 10,667 bytes before
the new compaction, confirming health entries dominate that document.

`ai_model_maintenance_catalogs:v1` is a separate document written only when
`_catalog_signature()` changes after `_strip_timestamps`; catalog persistence
is ordered before the runtime write that drops a legacy embedded copy. Its
observed stored value was ~22 KB. The observed maximum request body 23,622 B
is consistent with a catalog write plus envelope, but without request keys
that attribution is an estimate, not proven.

### 3.3 Other keys

- `ai_test_snapshot:v1` (`backend/ai/test_snapshot.py`): already compact
  (`compact-v1`); semantic signature ignores only `created_at`, writes once on
  a changed complete test, and skips identical repeats/partial/cancelled runs.
  Supplied stored baseline ~15.2 KB; complete runs are occasional.
- `ai_model_candidates:v1` (`backend/ai/candidate_pool.py`): compact candidate
  feed republished after a completed complete test. Its publish refreshes a
  timestamp used by the 24 h restore TTL, so it is left unchanged; ordinary
  small feeds do not explain 102 writes over 10 KB.
- `anti_edit_delete_archive_shard:*` legacy fallback
  (`backend/db/client.py::_aed_save_shards_sync`): reads shards, compares
  serialized values and writes only changed shards. The supplied shard values
  were ~75 KB and ~26 KB; the observed maximum body 23,622 B is below both
  shard sizes, so the source and supplied evidence do not support shard
  rewrites in that sample. Modern AED storage uses dedicated tables, not
  `bot_settings`.
- Small settings writers (`fallback_settings.update`,
  `content_language.set_language`, `optional_traffic_service.set_enabled`,
  `ghost_seen_v2._persist_allowed_to_db`): already skip unchanged values
  (module comparison or exact `_bot_settings_known` value), and their bodies
  are small. They cannot account for the 102 writes over 10 KB.
- No duplicate independent writer was found writing the same large key through
  a separate path; interaction, maintenance runtime and catalogs each have one
  owning module, and the DB put gate prevents exact unchanged resends within a
  process.

## 4. Verified root causes and remaining redundancy

1. **Interaction generated companion duplication.** For a Default/Edit
   completion, `attach_edit_interaction` generates `companion_text(prompt,
   chat_modes.mode_label(info["mode"]))`. This text is deterministically
   derived from the stored prompt (1200-character excerpt), the mode label and
   the active dashboard font through `apply_font`. It was persisted verbatim
   alongside the other answer fields, and every lifecycle update reserialized
   it. The previous optimization removed only byte-identical aliases
   (`display_prompt == prompt`, `response_text == join(rendered_chunks)`,
   `rendered_chunks == [companion_text]`); it did not derive the generated
   companion itself.
2. **Maintenance derived `expires_at` duplication.** Every successful model
   health entry stored both `last_tested_at` and the exact derived
   `expires_at = last_tested_at + 24 h`. With many tested models this repeated
   32-character timestamp dominates `ai_model_maintenance:v1` and every
   runtime write.
3. **Unchanged-value suppression already exists** in the main paths: DB
   known-value cache, interaction `update_request` semantic comparison,
   maintenance runtime/catalog signatures, snapshot signature and the small
   settings writers. No safe missing unchanged write guard was found for the
   large keys beyond those; the remaining writes are state transitions and
   crash-safety boundaries that must stay.
4. **Request attribution is not fully reconcilable from supplied logs.** The
   median ~16.2 KB and 102/128 writes over 10 KB are consistent with frequent
   interaction document writes and/or maintenance runtime writes at their
   observed stored sizes, with rare catalog/snapshot writes near the upper
   bound. The ~233 KB interaction stored value cannot produce the observed
   maximum if it was rewritten during the sample, so any production figure
   for that key is uncertain.

## 5. Implemented changes

- `backend/ai/chat_interaction.py`:
  - Added `_companion_body`, `_current_dashboard_font`, `_styled_with_font`,
    `_derive_generated_companion` and `_reconstruct_companion`.
  - `_storage_record` now drops `companion_text` only when it exactly equals
    the generated render for the stored prompt, one of the current mode labels
    and the current dashboard font, and stores the small `companion_mode` /
    `companion_font` markers instead. `rendered_chunks` is still dropped only
    when it equals `[companion_text]` (using the original companion value).
  - `_sanitize_record` reconstructs the missing companion from the markers and
    restores `rendered_chunks` from it when the chunks key is absent. Legacy
    documents with explicit `companion_text`/`rendered_chunks`, arbitrary
    custom companion text, and all other fields remain unchanged and readable.
- `backend/ai/model_maintenance.py`:
  - `_compact_testing_policy_for_storage` runs only on the deep-copied stored
    document in `_document`, removing `expires_at` only when status is
    `AVAILABLE` and the explicit value equals `last_tested_at + 24 h`.
  - `_normalize_testing_policy` keeps an explicit legacy `expires_at` exactly,
    and reconstructs the derived expiry only when absent for an `AVAILABLE`
    entry with `last_tested_at`.
- No change was made to key names, schemas, SQL/migrations,
  `DATABASE_ARCHITECTURE.md`, persistence ordering, failed-write rollback
  behavior, locks, or feature data.

## 6. Offline fixture measurements

All numbers are synthetic offline measurements, not live production captures.

| Fixture | Before | After | Reduction |
|---|---:|---:|---:|
| Single interaction edit record, 8,000-char answer, 1,220-char prompt, default font: previous formatter vs current formatter | 11,154 B | 9,862 B | 1,292 B (11.6%) |
| Same interaction fixture in regression test with `serif_bold` font: explicit legacy-shape document vs current stored document | 36,248 B | 9,892 B | 26,356 B (72.7%; includes earlier alias duplication and this change) |
| Maintenance runtime fixture with 80 `AVAILABLE` health entries: expanded explicit `expires_at` document vs compact stored document | 10,667 B | 7,387 B | 3,280 B (30.8%; 41 B per entry) |

Write counts remain unchanged except for pre-existing no-op suppression:

| Operation | Result |
|---|---|
| Interaction identical `update_request` | 0 writes |
| Interaction write failure | returned False; persisted document and local state unchanged; retry not suppressed |
| Interaction restart/load then identical update | 0 writes; restored companion/chunks/response/capabilities exact |
| Maintenance unchanged `_persist_locked` | 0 writes |
| Maintenance write failure then retry | first returns False, retry writes once |
| Maintenance restart/load then `_persist_locked` | 0 writes; derived expiry restored |

Production estimates (clearly estimates, not measured): a ~13 KB maintenance
document with roughly 100 `AVAILABLE` health entries would be about 4 KB
smaller per runtime write (~30% of the health section). Each generated
interaction edit record saves its companion render (about 1.3 KB for the
default-font fixture, more for decorated fonts) on every subsequent document
write while it remains in the bounded history. The number of records and
writes in production is unknown, so no total production bandwidth decrease is
claimed.

## 7. Safety boundaries and remaining gaps

- No user data is truncated, expired or discarded. Derived fields are
  reconstructed on read; arbitrary companion text, legacy explicit values,
  sources, capabilities, results, catalogs, cooldowns and recovery state are
  preserved.
- Cross-process correctness and durability ordering are unchanged: one atomic
  upsert per changed document, signatures advance only after success, and
  boundary/handoff writes still happen before the actions they protect.
- The maintenance compaction relies on the current reader restoring a missing
  `AVAILABLE` `expires_at` from `last_tested_at + 24 h`. Current readers load
  both legacy explicit documents and new compact documents; an older rolled-
  back reader would treat a compact entry as immediately due for retesting,
  which is a functional freshness change only, not data loss.
- Not verified against live Supabase/Render: actual request key attribution,
  current stored document sizes, the ~233 KB interaction value's age, and
  post-deployment request counts/bytes. Deployment plus comparable
  post-deployment measurement is required before claiming production bandwidth
  savings.
