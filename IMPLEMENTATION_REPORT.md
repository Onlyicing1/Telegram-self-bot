# Implementation report — P0 `bot_settings` write reduction (2026-12-31)

## 1. Status, baseline and stage

**Completed stage:** source-verified investigation and smallest safe persisted
payload reductions for `ai_chat_interaction_requests:v1` and
`ai_model_maintenance:v1` under the P0 task "Reduce Unnecessary and Oversized
bot_settings Writes".

**Repository state at start:** `Onlyicing1/Telegram-self-bot`, branch `main`.

- Local `main` and `origin/main` were aligned to
  `dcf44a2e1435be9765d3cf32c977513ca7dd6f79`
  (`perf: cache scheduler next-run hints with mutation invalidation`) with a
  clean working tree.
- Existing stash `stash@{0}` (pre-existing Appearance WIP) and all Git history
  were preserved. Earlier `bot_settings` optimizations in commits `732a6a1`,
  `90a0541`, `302532a`, `0037863`, `36e3114`, `95741ac` were not repeated or
  undone.

**Next stage:** commit/push verification (completed at delivery, see final
delivery report) and separately deployment plus live, key-attributed
measurement of `POST /bot_settings` counts and request-body bytes. No
deployment, production account access, production read/write or bandwidth
claim is made here.

## 2. Verified write paths, keys and root causes

The full source trace is in `INVESTIGATION.md`. Summary:

- `backend/db/client.py::_bot_settings_put_sync` is the single gate: exact
  known values are skipped within the process (`_bot_settings_known`), writes
  use atomic upsert when supported, and failed writes forget the known value
  and return `False`.
- `ai_chat_interaction_requests:v1` (`backend/ai/chat_interaction.py`): every
  changed lifecycle update rewrites the entire bounded document
  (`MAX_REQUESTS = 100`). A successful Default/Edit response writes twice
  (register/`edit_ready`, completion); Replace writes five times (register,
  `helper_sent`, `running`, `delivering`, final). `update_request` already
  suppresses semantically identical updates (ignoring only `updated_at`).
  **Verified root cause:** generated `companion_text` is a deterministic
  render of the stored prompt, mode label and active dashboard font, but was
  persisted verbatim beside the other answer fields and reserialized on every
  update.
- `ai_model_maintenance:v1` (`backend/ai/model_maintenance.py`):
  `_persist_locked` already skips unchanged runtime state via
  `_state_signature` (excluding catalogs and `updated_at`) and advances its
  signature only after a successful write. Writes occur on schedule/toggle
  changes, due-boundary advances before jobs, automatic testing gate, job
  results, recovery and panel test payload recording. **Verified root cause:**
  every `AVAILABLE` health entry stored both `last_tested_at` and the derived
  `expires_at = last_tested_at + 24 h`; health entries dominate the ~13 KB
  runtime document.
- `ai_model_maintenance_catalogs:v1` is separate and written only on semantic
  catalog changes (`_catalog_signature` strips timestamps). Observed stored
  value ~22 KB.
- Other keys: `ai_test_snapshot:v1` is already compact with changed-only
  writes; `ai_model_candidates:v1` is a compact feed refreshed with a
  meaningful publish timestamp; legacy AED shards compare and write only
  changed shards (observed 75/26 KB shards exceed the observed 23,622 B max);
  small settings writers already skip unchanged values and cannot explain 102
  writes above 10 KB.
- Supplied production logs lack `bot_settings.key`, so exact per-key
  attribution is not verified. The ~233 KB stored interaction value also
  cannot have produced the observed 23,622 B max if it was rewritten in the
  sample; it may predate earlier compaction or have had no writes in that
  sample.

## 3. Exact files changed

| File | Change |
|---|---|
| `backend/ai/chat_interaction.py` | Added helpers `_companion_body`, `_current_dashboard_font`, `_styled_with_font`, `_derive_generated_companion`, `_reconstruct_companion`. `_storage_record` omits `companion_text` only on exact generated-render match and stores small `companion_mode`/`companion_font` markers; `_sanitize_record` reconstructs it and missing `rendered_chunks` on read. Legacy explicit/custom companion text remains verbatim and readable. |
| `backend/ai/model_maintenance.py` | Added storage-only `_compact_testing_policy_for_storage` called in `_document` on the deep-copied state; omits `expires_at` only when an `AVAILABLE` entry's value equals `last_tested_at + MODEL_SUCCESS_TTL_SECONDS`. `_normalize_testing_policy` preserves explicit legacy `expires_at` and reconstructs only the derived missing value. |
| `tests/test_outbound_write_minimization.py` | Added focused regressions for generated companion compaction, exact restoration with a changed dashboard font, unchanged no-op write suppression, failed-write local-state safety, restart recovery, legacy explicit compatibility and byte-size reduction; and for maintenance derived-expiry compaction, exact restore, unchanged no-op, failed-write retry, restart and legacy explicit expiry compatibility. |
| `INVESTIGATION.md` | Replaced in full with the current P0 baseline, source-level write-path trace, root causes, safety boundaries, fixture measurements and production gaps. |
| `IMPLEMENTATION_REPORT.md` | Replaced in full with this actual implementation state. |

No schema, SQL, migration, RPC, `DATABASE_ARCHITECTURE.md`, key format, new
persistence layer, scheduler, executor or background loop was added or changed.

## 4. Optimization and why it is safe

### 4.1 Interaction generated companion derivation

Generated companion text is rendered from `_prompt_excerpt(prompt)`, a mode
label and `apply_font` with the persisted dashboard font. The storage layer
compares the in-memory companion against the exact deterministic render using
the current font and known mode labels. Only on an exact match does it store
`companion_mode` and `companion_font` instead of the full text; arbitrary
custom text or text generated under a different font is stored verbatim.
`rendered_chunks` is still dropped only when it exactly equals the original
`[companion_text]`.

On load, the explicit field wins if present, so previously stored legacy
documents are unchanged. If `companion_text` is absent and the font marker is
present, the loader reconstructs the exact text with the stored font, then
reconstructs `rendered_chunks` as before when that key is absent. Capabilities,
response text, sources, prompts and all lifecycle state remain untouched. The
in-memory shape returned by `get_request` is unchanged.

### 4.2 Maintenance derived expiry omission

`_document` compacts only a deep copy of the state used for serialization,
leaving live state and the semantic signature (which includes the full
logical expiry) unchanged. An `AVAILABLE` entry's expiry is removed only when
it equals `last_tested_at + MODEL_SUCCESS_TTL_SECONDS`; failed entries with
`retry_at`/`failures` and any non-derived explicit expiry are stored as-is.
The loader keeps explicit values and derives the standard 24 h expiry only
when an `AVAILABLE` entry with `last_tested_at` has no stored expiry. No
health entry, model result, cooldown, recovery deadline or catalog is lost.

### 4.3 Preserved persistence guarantees

- One atomic `bot_settings` write per changed document, unchanged exact writes
  still skipped.
- `update_request`, maintenance runtime/catalog signatures and snapshot
  signatures still perform semantic no-op suppression; failed writes still
  return failure without advancing cached persisted-state assumptions.
- Boundary/handoff/answering durability writes and their order are unchanged.
- Existing readers load both legacy documents and new compact documents; no
  user data is truncated, discarded or expired.

## 5. Before/after bytes and write counts (offline fixtures and estimates)

All byte figures are synthetic offline fixtures, not live production captures.

| Fixture | Before | After | Reduction |
|---|---:|---:|---:|
| Single interaction edit record, 8,000-char answer, 1,220-char prompt, default font: prior formatter vs current formatter | 11,154 B | 9,862 B | 1,292 B (11.6%) |
| Interaction regression fixture with `serif_bold`: explicit legacy-shape document vs current stored document | 36,248 B | 9,892 B | 26,356 B (72.7%; includes earlier alias duplication and this change) |
| Maintenance runtime fixture with 80 `AVAILABLE` health entries: expanded explicit expiry vs compact stored | 10,667 B | 7,387 B | 3,280 B (30.8%, 41 B/entry) |

Observed/source-traced write counts:

| Operation | Writes / result |
|---|---|
| Interaction identical `update_request` | 0 (persisted document unchanged) |
| Interaction failed write | returns `False`; local and persisted state unchanged; retry not suppressed |
| Interaction restart/load then identical update | 0; companion/chunks/response/capabilities restored exactly |
| Maintenance unchanged `_persist_locked` | 0 |
| Maintenance failed write then retry | first returns `False`; retry lands once |
| Maintenance restart/load then `_persist_locked` | 0; derived expiry restored |

Production estimates (not measured): a ~13 KB maintenance document with about
100 `AVAILABLE` entries would be roughly 4 KB smaller per runtime write
(~30% of its health portion). Each generated interaction edit record saves
about 1.3 KB (default-font fixture; more with decorated fonts) on every
subsequent write while retained. Total production savings depend on the
unknown number of records/writes and are not claimed.

## 6. Checks run and results

All commands ran offline with existing dependencies.

- Initial focused suites:
  `python3 -m pytest -q tests/test_outbound_write_minimization.py tests/test_supabase_bandwidth_hotspots.py tests/test_chat_interaction_modes.py tests/test_model_maintenance.py`
  → **167 passed**.
- First full run after adding tests:
  `python3 -m pytest -q` → **1 failed, 9,136 passed, 27 skipped** in 175.65 s.
  The failure was an existing raw persisted-shape assertion in
  `tests/test_auto_delete_mode_and_interactions.py::test_edit_followup_denied_for_unsupported_tool_capabilities`
  that requires `capabilities.answer_is_wrong == False` to remain present in
  stored JSON. The small capability-flag pruning was removed to preserve that
  compatibility; only the larger companion-derivation change remained.
- Post-fix targeted check:
  `python3 -m pytest -q tests/test_auto_delete_mode_and_interactions.py::test_edit_followup_denied_for_unsupported_tool_capabilities tests/test_outbound_write_minimization.py::test_chat_interaction_generated_companion_compacted_font_restart_and_legacy -s`
  → **2 passed**, including
  `INTERACTION_COMPANION stored_bytes=9892 explicit_bytes=36248`.
- Maintenance focused compaction test with `-s` printed:
  `MAINTENANCE_EXPIRY compact_bytes=7387 expanded_bytes=10667 writes=2`
  (**2 passed** for the two new focused tests with `-k` selection).
- Final focused re-run after the compatibility fix and report edits:
  `python3 -m pytest -q tests/test_outbound_write_minimization.py tests/test_supabase_bandwidth_hotspots.py tests/test_chat_interaction_modes.py tests/test_model_maintenance.py`
  → **167 passed** in 4.76 s (exit 0).
- Final full suite: `python3 -m pytest -q`
  → **9,137 passed, 27 skipped, 5 warnings in 174.59 s** (exit 0).
- `python3 -m compileall -q backend tests` → pass (exit 0).
- `git diff --check` → pass (exit 0).

The preserved `AI_LATENCY_TRACE` documentation contract line below is kept
unchanged so the existing latency-report test continues to verify it.

## 7. Remaining production gaps

1. Production logs did not include `bot_settings.key`; no exact per-key
   attribution of the 128 sampled writes (or the ~233 KB stored interaction
   value's age) is verified.
2. No live Render/Supabase read or write was performed here; stored-size and
   request-body figures are supplied baselines or synthetic fixtures.
3. Deployment plus comparable post-deployment measurement of request counts
   and request-body bytes per key is required to verify actual production
   bandwidth reduction. No production bandwidth decrease is claimed.
4. Current readers load both legacy and compact forms; an older rolled-back
   reader would treat a compact `AVAILABLE` entry without `expires_at` as due
   for immediate retesting (freshness only, no data loss).

## Appendix — preserved latency trace example (unchanged)

AI_LATENCY_TRACE id=9f3a1c7d2e40 outcome=success total_ms=1619.8 stage_count=11 dropped=0 skipped=0 provider=gemini model=gemini-2.5-flash provider_calls=2 provider_retries=0 tool_calls=0 db_calls=6 db_ms=48.2 stages=telegram_update:1.8:ok,semaphore_wait:0.3:ok,config_load:12.4:ok,telegram_context:41.6:ok(messages=10),ai_history_restore:26.7:ok(depth=1,count=50),context_build:1.2:ok(depth=1),prompt_build:8.9:ok(depth=1),provider_request:1498.3:ok(depth=1,attempt=1,call=primary),conversation_update:0.6:ok(depth=1),ai_engine:1536.9:ok,telegram_delivery:26.8:ok(chunks=1)
