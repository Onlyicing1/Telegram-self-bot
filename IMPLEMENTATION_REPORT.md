# Implementation Report — Task Model Routing Reliability: Stored Routes, Failure Taxonomy, Durable Evidence

**Date:** 2026-12-11

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), branch `main`

**Starting HEAD:** `f3fee68c093745b9132b14070075fa2fea2023ba`

**Implementation commit:** `7b5f80ca35960e31061034ddcfe0758714b36077`

**Report commit:** `fc868e81e834ce85a2113616caf0c8222f94ab7a`

**Remote integration:** `origin/main` advanced during delivery with
`270520a` (occurrence model-routing snapshot), `ebb260a` (merge) and
`9d013cb` (investigation). Those commits are merged, not overwritten. The
merge commit is recorded in the task delivery summary and must be an ancestor
of remote `main`.

**Status:** implemented, validated offline, merged with the newer remote work,
committed and pushed. No live Telegram action, provider request, SQL
statement, Supabase change or Render change was made.

---

## 1. What was wrong

The previous per-task routing implementation claimed three separations that
did not exist in the code:

1. **Definition validation and catalog validation were not separated.** Every
   read of a stored manual route called `normalize_routing`, which called
   `valid_pair`, which read the process discovery cache or the curated offline
   catalog. A live-only model stored from a complete live catalog was therefore
   unreadable after a restart while the discovery cache was empty, stale or
   curated. It raised `invalid_model_routing` even though the stored structure
   was valid.
2. **There was no `catalog_unavailable` outcome.** A model missing from a
   non-authoritative catalog was mislabelled as an invalid/invented definition.
3. **A failed execution lost its routing evidence.** `provider_matrix`, the
   configured/actual pair and the precise reason existed only on a successful
   response or in logs. `TaskPreparationError` carried only the attempt log, so
   `handle_failure` persisted `provider_failure` with no matrix and no specific
   routing reason.
4. **An empty configured fallback list produced `fallback_exhausted: True`.**
   `ProviderManager._fallback` always claimed exhaustion, even when the task had
   configured no fallback at all.
5. **Repository row-mapping errors were treated as transport failures.** In
   `SupabaseTaskRepository.get_task`, `list_tasks`, `list_due_tasks`,
   `list_event_tasks` and the occurrence/step/History reads, the row was mapped
   inside the same `try` as the request. A `ValueError` from validation was
   caught by the broad handler, reported as a Supabase outage and replaced by
   the in-memory fallback — potentially replacing a successful query answer
   with an empty local one.
6. **Occurrence snapshots needed explicit proof, not only a comment.** The
   newer remote work (`270520a`) added the durable
   `ai_task_occurrences.model_routing` snapshot. The merged final state keeps
   that snapshot immutable, and this delivery's structural read applies to it
   and to the legacy task-row fallback.

## 2. Implemented behaviour (merged final state)

### 2.1 Structural read vs catalog validation

`backend/ai/task_model_routing.py`:

- `normalize_routing(value, *, require_catalog=True)` keeps the catalog-backed
  definition-time default and supports `require_catalog=False` for structural
  validation only.
- `catalog_snapshot(provider) -> (ids, authoritative)` reads the ONE existing
  discovery source. It reports authoritative only when the cached discovery
  completed with status `ok` and source `api`. The curated offline list is
  explicitly non-authoritative.
- `_pair_problem()` returns a distinct reason: `not_registered` when an
  authoritative catalog proves the pair absent; `catalog_unavailable` when no
  authoritative catalog can prove it. The existing `valid_pair` seam remains
  the acceptance check, so selector/catalog callers keep one contract.
- `routing_from_task`, `routing_for_manager` and `describe` validate structure
  only, so a live-only stored pair stays readable and displayable.
- `backend/ai/task_wizard.py::draft_from_task` also reads the stored route
  structurally, so Edit → reopen works with a degraded catalog. Saving still
  re-proves the pair (`routing_problem`).
- `backend/ai/database/task_repository.py` validates stored task AND occurrence
  routing structurally. The production creation path (`TaskCandidate`,
  `TaskCreationService`, `TaskManagementService`) remains catalog-backed.
- `TaskExecutionCoordinator._task_routing(occurrence, task)` prefers the
  occurrence's immutable snapshot and falls back to the task row only for a
  legacy empty snapshot — both structurally, without writing the value back.

### 2.2 The routing failure taxonomy

`ProviderManager.chat` and `TaskExecutionCoordinator` now distinguish:

| Reason | Condition |
|---|---|
| `invalid_model_routing` | The stored request structure is invalid (not an object, missing provider/model, unknown fields, bad fallback shape/scope). No provider call is made. |
| `catalog_unavailable` | Definition-time pair cannot be proven because no authoritative catalog is available (empty, failed, partial or curated). Stored reads are NOT rejected by this condition. |
| `not_registered` | The configured provider is absent from the manager registry, or an authoritative catalog proves the model absent. |
| `cooling_down` | The provider or the exact (provider, model) pair is in health cooldown, quarantine or model-level unavailability. |
| `attempted_in_this_execution` | The exact pair was already attempted by this occurrence's shared attempt log. It is never asked twice. |
| `no_remaining_configured_candidate` | The configured primary failed (or no candidate is runnable) and the task configured NO fallback. `fallback_exhausted` is `False`. |
| `provider_request_failed` | At least one configured fallback existed and the request attempt(s) failed; `fallback_exhausted` is `True`. The matrix keeps each candidate's own category. |

The manager still owns candidate selection and fallback order. Execution still
uses the same `ProviderManager.chat` path and the same `ToolExecutor`; no
second router, executor, scheduler or execution boundary was added. The
upstream occurrence snapshot is the routing input, not a second authority.

### 2.3 Failed executions persist their routing evidence

`backend/ai/task_execution.py`:

- `TaskPreparationError` now carries `routing_evidence`, a bounded
  `provider_matrix` and `routing_reason`.
- `AIActionPreparator.prepare` attaches the manager's failure metadata to the
  raised error; the successful path is unchanged.
- `_prepare_calls` and `prepare_validated` preserve the FIRST failure that
  carried routing evidence. Later regeneration rounds can only report
  `attempted_in_this_execution`; that must not erase the root provider failure.
- `handle_failure` persists `failure_reason`, `provider_matrix`,
  `model_routing` (configured/actual pair, fallback decision, attempt order) and
  the existing `provider_attempts` in the occurrence's `error_metadata`. It also
  carries a successful routing decision into an action-failure record.
- Persisted matrix entries are bounded to 12. A failed candidate's raw provider
  message is NOT persisted; its normalized `category` is. Skip reasons stay
  because they are taxonomy tokens (`cooling_down`, `not_registered`,
  `attempted_in_this_execution`).

### 2.4 Repository mapping is a data failure, not an outage

`backend/ai/database/task_repository.py`:

- `TaskRepositoryMappingError(ValueError)` with `reason = "row_mapping_failed"`.
- `_map_record` / `_map_rows` map rows OUTSIDE the transport `try`.
- The durable transport try now ends before row mapping in `get_task`,
  `list_tasks`, `list_due_tasks`, `list_event_tasks`, all occurrence reads, step
  reads and History reads.
- A successful query marks Supabase healthy, then a mapping/validation failure
  raises `TaskRepositoryMappingError`. It does NOT call `_degrade`, does NOT
  set `fallback_active` and does NOT substitute in-memory rows.
- A genuine transport failure keeps the existing fallback behaviour.

### 2.5 Immutable occurrence snapshots

The merged final state copies `ai_tasks.model_routing` into every new
occurrence ONCE. The snapshot is immutable on transitions (including
`model_routing`), survives retry/resume/park, and still wins over a later task
edit. This delivery adds the same structural-read guarantee: a stored live-only
model is readable and runnable from the snapshot or from a legacy task-row
fallback while the catalog is empty, stale or curated.

## 3. Files changed (final tree vs `f3fee68`)

| File | Change |
|---|---|
| `backend/ai/task_model_routing.py` | Taxonomy constants and `TaskModelRoutingError.reason`; `catalog_snapshot`; structural vs catalog validation; stored reads no longer catalog-dependent. |
| `backend/ai/providers/manager/manager.py` | Structural request validation; distinct no-eligible reasons; model-level cooling skip; empty-fallback exhaustion correction; failure metadata; auto-routing visible behaviour preserved. |
| `backend/ai/task_execution.py` | Bounded provider matrix; routing evidence on `TaskPreparationError`; first-failure preservation; persistence of reason/matrix/routing on failure; structural stored-route read. |
| `backend/ai/database/task_repository.py` | `TaskRepositoryMappingError`; mapping outside transport try; structural stored-routing validation; merged occurrence snapshot field/copy/immutability. |
| `backend/ai/task_wizard.py` | Reopening a stored task validates structure only. |
| `tests/test_task_routing_reliability.py` | **New**, 15 behavior tests (list below). |
| `tests/test_task_routing_snapshot.py` | **Merged upstream**, 14 occurrence-snapshot tests, all passing. |
| `tests/test_taskloom_model_routing.py` | Updated the manager invalid-route test to a structural defect and added a stored live-only model success case. |
| `tests/test_outbound_bandwidth_policy.py` | Date-independent rollover test (test-only correction). |
| `tests/test_render_bandwidth_sources_diagnostic.py` | Uptime-independent six-hour test (test-only correction). |
| `IMPLEMENTATION_REPORT.md` | This report. |
| `INVESTIGATION.md` | The newer remote Task #22 investigation is kept, with a post-fix status note and corrected §3.2/§7.2 statements so it no longer describes the fixed catalog-dependent reads as current. |
| `DATABASE_ARCHITECTURE.md`, `supabase/migrations/20261210100017_add_occurrence_model_routing.sql` | Merged upstream occurrence-snapshot documentation and applied migration record. NOT authored by this delivery. |
| `tests/test_database_architecture_doc.py`, `tests/test_database_setup_order.py`, `tests/test_private_message_db_security.py` | Merged upstream migration-inventory updates (46 files). NOT authored by this delivery. |

No change to the ProviderManager's routing authority, `ToolExecutor`,
scheduler/execution boundaries, Supabase schema state beyond the merged
upstream record, Render configuration, or provider registry membership. This
delivery did not edit `DATABASE_ARCHITECTURE.md` or any migration.

## 4. Regression coverage and exact results

`tests/test_task_routing_reliability.py` (15 tests, all use the real routing /
manager / repository code; catalog tests replace the discovery SOURCE with a
genuinely empty one, not the routing decision):

1. `test_stored_live_only_model_reads_without_any_catalog`
2. `test_stored_manual_route_survives_restart_and_due_query`
3. `test_catalog_unavailable_is_distinct_from_invalid_structure`
4. `test_invalid_model_routing_is_reported_without_a_provider_call`
5. `test_not_registered_configured_provider_is_its_own_reason`
6. `test_cooling_provider_is_its_own_reason`
7. `test_attempted_pair_is_its_own_reason`
8. `test_empty_configured_fallback_list_is_not_exhaustion`
9. `test_actual_request_failure_is_its_own_reason`
10. `test_success_metadata_names_the_actual_model`
11. `test_failed_execution_persists_matrix_and_routing_reason`
12. `test_coordinator_keeps_manager_evidence_on_preparation_failure`
13. `test_mapping_error_is_not_a_supabase_transport_failure`
14. `test_transport_failure_still_uses_the_fallback`
15. `test_occurrence_snapshot_is_deep_copied_and_immutable`

Commands and results on the merged tree:

- New reliability file alone: **15 passed**.
- `tests/test_task_routing_snapshot.py` (merged upstream): **14 passed**.
- Focused merged set (new file, snapshot, task model routing, Taskloom routing,
  selector catalog, execution, repository, both corrected tests and the three
  database-documentation tests): **179 passed, 0 failed**.
- Full suite: **8,414 passed, 27 skipped, 0 failed** in 159.48 s.
- `python -m compileall -q backend`: exit 0.
- `git diff --check`: exit 0.

Existing coverage retained and re-run: the shared execution-scoped attempt log,
the Telegram selector/catalog path, the edit round trip, repository
CAS/fallback, preparation failure diagnosis, provider mesh and media failure
reporting.

## 5. The two previously failing tests

Both were reproduced independently on the implementation tree and on an
isolated, non-destructive worktree at the pre-implementation baseline
`2a0a4c7`. Both failed identically in both places. They were NOT caused by the
routing work, and they were genuine TEST defects:

### 5.1 `test_outbound_bandwidth_policy::test_utc_month_rollover_ignores_the_previous_month_floor`

- Failure: `assert 100 == 0` for `monthly_used_bytes` (and the floor remained
  3,600,000,000 instead of `None`).
- Cause: the test derived `MONTH` from `datetime.now(UTC)` and then asserted a
  rollover at the fixed instant `2026-12-01`. On 2026-12-11, `MONTH` is
  `2026-12`, so the "rollover" instant was in the SAME month. The
  implementation correctly kept the current month's counters and floor. In any
  month except December the test passed by accident.
- Fix (test only): the stored day/month/floor are now derived from the fixed
  rollover instant minus one day, so the previous month is explicit and the
  assertion tests a real rollover.
- Baseline result at `2a0a4c7`: same failure. Current result: **passed**.

### 5.2 `test_render_bandwidth_sources_diagnostic::test_maybe_run_is_bounded_to_six_hours`

- Failure: `result["ran"]` was `False` for the "due" call.
- Cause: the test set `_last_run = 0.0` and expected the six-hour interval to
  have elapsed. The implementation compares `time.monotonic() - _last_run`,
  and monotonic is PROCESS/HOST uptime, not wall time. On a fresh VM the clock
  is far below six hours, so the call was correctly `not_due`.
- Fix (test only): the previous run is placed exactly one interval plus one
  second in the past.
- Baseline result at `2a0a4c7`: same failure. Current result: **passed**.

Neither test was weakened or deleted; both now assert their stated intent
more precisely.

## 6. Remaining full-suite failures

**None.** The earlier three failures in the database-documentation suites were
fixed by the merged upstream delivery, which updated the migration inventory to
the repository's actual 46 files. This delivery did not edit
`DATABASE_ARCHITECTURE.md` or the migrations; it verified the merged result.
The full suite is green after the merge.

## 7. Limitations — what was NOT verified live

- No live Telegram callback, panel edit or Task #22 execution was triggered.
- No live AI provider request was made; routing was exercised against real
  `ProviderManager` code with deterministic provider doubles.
- No SQL was executed and no Supabase schema, migration or data was changed.
- No Render service, environment variable or deployment was changed.
- The tests run in this workspace against Python 3.12 and the pinned
  `backend/requirements.txt`; the owner's Render runtime was not observed.
- The `.venv/` used for validation is local, gitignored and not committed.
- The newer remote occurrence-snapshot migration is recorded as applied by its
  author; this delivery did not query the live database to re-verify it.

## 8. Remaining blockers

None for this delivery. Live acceptance (a real Task #22 occurrence with the
manual Gemini route and a degraded catalog) remains unverified because live
providers, SQL and Telegram actions were explicitly out of scope.

## 9. Delivery

- Branch: `main`
- Implementation commit: `7b5f80ca35960e31061034ddcfe0758714b36077`
  (`fix: harden stored task routing and failure evidence`)
- Report commit: `fc868e81e834ce85a2113616caf0c8222f94ab7a`
  (`docs: record task routing reliability delivery`)
- Upstream integration: `9d013cbeee29850d683500822ff7f3eebe09f0fd` merged;
  the merge commit is created after this report and is recorded in the task
  delivery summary.
- Push target: the connected repository's `origin/main`, normal fast-forward
  push only. No rebase, force-push or history rewrite.
- Remote verification after the push: `git fetch origin`,
  `git rev-parse origin/main`, and `git merge-base --is-ancestor
  7b5f80ca35960e31061034ddcfe0758714b36077 origin/main`. The exact resulting
  remote HEAD is stated in the task delivery summary; the implementation and
  merge commits must be ancestors of it.
