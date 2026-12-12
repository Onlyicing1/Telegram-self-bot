# Implementation Report — Incremental AED Archive Persistence

**Date:** 2026-12-12

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), branch `main`

**Status:** implemented, measured offline, tested and delivered. No Supabase SQL,
schema change, migration, Render change or live provider/Telegram action was
made.

---

## 1. Exact root cause

Every Anti-Edit / Anti-Delete capture called
`backend.services.anti_edit_delete_service._save_rows()` with the owner's
**complete** bounded archive. In the dedicated store that called
`backend.db.client.aed_save_entries()`, whose writer did this:

1. Build a payload for **every** row (`_aed_entry_payload`), adding a fresh
   `updated_at` to each payload.
2. Send ONE `upsert(payloads, on_conflict="id")` containing the whole archive.
3. Delete the owner's rows whose ids were not in that payload.

So one new message rewrote all retained rows. With 441 existing rows and about
680 bytes per row, one event sent roughly 300 KB. The observed 22 POSTs in five
minutes therefore sent about 6.67 MB, and PostgreSQL counted one row update per
rewritten row (about 147,979 updates against 705 inserts). The ids and content
were unchanged; only `updated_at` differed, and that alone made every row an
update.

The in-process idempotency registry only suppresses an exact redelivery for 15
minutes. It does not suppress the full-archive rewrite for each genuinely new
snapshot, edit or deletion.

## 2. Secondary finding — `ai_test_snapshot:v1`

The 289 KB PATCH is a different, bounded path:

- `backend/ai/test_snapshot.py` writes ONE `bot_settings` document after a
  **completed, non-partial** Test Modules diagnostic
  (`backend/bot/handlers/ai_test_progress.py::_persist_test_snapshot`).
- A partial run is explicitly skipped, so it cannot replace a good snapshot.
- The document is capped at `MAX_DOCUMENT_BYTES = 512 KiB`, with a deterministic
  truncation marker.
- The size is the required data: provider metadata, model catalog and one
  result per tested model, used to restore the panel without a live run.

The source confirms this is neither an automatic repeated write nor an
avoidable duplicate. It is one explicit write per completed diagnostic. **No
change was made**; removing any section would break the cached-results feature.

## 3. The fix

One persistence mechanism, changed in place. No second store, table, migration
or schema change.

### 3.1 Store layer (`backend/db/client.py`)

`_save_aed_entries_sync(owner_id, rows, previous=None)` now:

- Compares each candidate row against the last durable row with the same id,
  using only the persisted archive columns. `updated_at` is excluded from the
  comparison because it is a write stamp, not content.
- **Upserts only new or actually changed rows.**
- **Deletes only ids that disappeared from the candidate set** (manual delete,
  clear, version trim, retention).
- Sends nothing when there is no change.
- Keeps the existing order: changed rows first, then removals, so a retry is
  idempotent.
- Chunks removals into groups of 100 ids to keep the request URL bounded.

`aed_save_entries()` keeps the same name and adds an optional
`previous` argument. Omitting it is still the one-time legacy import, where the
dedicated archive is empty by contract.

### 3.2 Service layer (`backend/services/anti_edit_delete_service.py`)

`_save_rows()` passes the last durable in-memory set (`_rows`) as `previous`.
That set is refreshed from the store under the existing lock before each
mutation. The service still returns the same row objects and preserves all
existing limits, retention rules and media cleanup.

## 4. Correctness preserved

- **New entries:** inserted with one-row upserts.
- **Edited entries:** each observed content edit keeps its own version row; the
  edit path inserts that one version. Unchanged versions are not rewritten.
- **Changed metadata on an existing row:** updated only when a persisted column
  actually differs.
- **Deletion recovery:** unchanged. A deletion still copies the last observed
  content, marks `recoverable=True` only when that content existed, and now
  writes only the deletion row.
- **Duplicates:** the deterministic id, the bounded idempotency registry and the
  existing-row check still suppress duplicate rows; a suppressed duplicate
  performs no write.
- **Restart recovery:** a reset process reloads the rows; the first new write
  diffs against those loaded rows.
- **Retention and limits:** `MAX_ARCHIVE_ROWS`, `MAX_VERSIONS_PER_MESSAGE`,
  media-object cleanup and the existing retention worker are unchanged. A
  trimmed or expired row is deleted by id, not by rewriting the archive.
- **Failure behavior:** a failed write leaves the in-memory set unchanged, as
  before. A later capture retries the same idempotent upsert.

## 5. Measured write and payload reduction

These are **test measurements** against the real service and store code, with a
fake PostgREST client, 441 seeded archive rows and one new captured message.
They are not live Supabase measurements.

| Measure | Before | After | Change |
|---|---:|---:|---:|
| Upsert batches for one capture | 1 | 1 | same |
| Rows in the upsert payload | 442 | 1 | −441 (−99.77%) |
| Compact JSON payload bytes | 299,445 | 558 | −298,887 (−99.81%) |
| `updated_at` rows rewritten | 442 | 1 | −441 |

The permanent regression test
(`tests/test_anti_edit_delete.py::test_write_volume_tracks_changes_not_archive_size`)
uses 441 seeded rows and reconstructs the old full-rewrite payload on the same
fixture:

```text
AED_WRITE archive=442 full_rewrite_bytes=307382 incremental_rows=1 incremental_bytes=556
```

The small difference between the two "before" numbers comes from the fixture
fields; both are about 300 KB, matching the live 310 KB POST payloads.

**Extrapolation from the observed live traffic:** 22 similar events would move
from about 6.67 MB of POST payload to about 12 KB, assuming one new row per
event. This is an estimate, not a live measurement. The live per-event count
depends on how many new snapshots, edits and deletions occur.

What is NOT reduced: each capture still performs the existing full archive
read (`load_rows_async(force=True)`). Those are reads, not the reported POSTs,
and changing them would alter restart/retention freshness semantics. The
reported write amplification is removed.

## 6. Regression tests

Added to `tests/test_anti_edit_delete.py` (the fake database now records the
exact upsert payloads and delete ids):

1. `test_a_capture_writes_only_the_new_archive_row`
2. `test_reprocessing_unchanged_archive_rows_writes_nothing`
3. `test_only_an_actually_changed_row_is_updated`
4. `test_an_edit_persists_only_its_new_version`
5. `test_deletion_recovery_persists_only_its_event_row`
6. `test_deleting_one_row_issues_only_its_delete`
7. `test_incremental_rows_survive_a_restart`
8. `test_write_volume_tracks_changes_not_archive_size`

Existing coverage for duplicate suppression, reaction-only updates, retention,
legacy import, migration transition and panel behaviour is unchanged and still
passes.

## 7. Test results

- `tests/test_anti_edit_delete.py`: **130 passed**.
- Focused AED and related suites (AED, AED DB security, AED silent logging,
  private-message DB security, database architecture documentation, canonical
  schema reconciliation, restricted-store retry, model-tester snapshot and
  results): **278 passed, 0 failed**.
- Full suite: **8,422 passed, 27 skipped, 0 failed** in 196.49 s.
- `python -m compileall -q backend`: exit 0.
- `git diff --check`: exit 0.

## 8. Files changed

| File | Change |
|---|---|
| `backend/db/client.py` | Diff-only AED upserts/deletes; no-op when unchanged; chunked removals; optional `previous` for the existing write path. |
| `backend/services/anti_edit_delete_service.py` | Pass the last durable row set to the existing store call. |
| `tests/test_anti_edit_delete.py` | Record write payloads; 8 regression tests; 441-row write-volume diagnostic. |
| `IMPLEMENTATION_REPORT.md` | This report. |

No change to `DATABASE_ARCHITECTURE.md`, migrations, schema, Render
configuration, environment variables, the Telethon client architecture, or the
`ai_test_snapshot` format.

## 9. Remaining uncertainties and live verification

- No live Supabase request, SQL statement or data inspection was performed.
  The reduction is proven on the real code with a fake store, not against the
  production database.
- The 22-POST / 6.67 MB and 147,979-update figures are the supplied live
  observations; this delivery did not reproduce them live.
- The full-archive read on every event remains. It is outside the reported POST
  write path; its live bandwidth contribution is not measured here.
- The legacy `bot_settings` shard store (only used before the dedicated
  migration) still rewrites its fixed four shard documents. The live project
  uses the dedicated table, so it is not on this path.
- Recommended live check after deployment: compare the next five-minute
  window's AED POST count/payload bytes with the earlier 22 POSTs / 6.67 MB,
  and confirm unchanged rows no longer receive a new `updated_at`.

## 10. Delivery

- Branch: `main`.
- Commit and remote SHA are recorded in the final task summary after push.
- Working tree must be clean; remote `main` must equal the pushed commit.
