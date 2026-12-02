# IMPLEMENTATION REPORT

**Reporting date:** 2026-12-02
**Delivery:** Recurring-task request efficiency — remove duplicate reads/writes
and the discarded prepare-ahead provider round while keeping durable task
state authoritative
**Base commit:** `b8f99af` (`feat: enforce staged monthly outbound bandwidth
policy`), verified equal to the delivery branch's starting point; no rebase,
reset or force-push was used
**Branch:** `freebuff/recurring-requests`
**Delivery commit:** the single commit carrying this report (`git log -1`)
**Status:** **IMPLEMENTED · TESTED OFFLINE · NOT LIVE VERIFIED.**

No SQL was executed, no Supabase schema or row was modified, and no live
Telegram, AI-provider, Supabase or Render request was made from this
workspace. Every request count below is derived from the source call graph and
exercised with transport doubles; it is not a production measurement.

---

## 1. Verified diagnosis

The recurring system is the single `TaskScheduler` →
`TaskExecutionCoordinator` → `ToolExecutor` path. Bio (`bio_set_text`),
Username (`username_set_text`) and message (`send_message`) tasks all use it;
none has a private scheduler, queue or AI call.

### 1.1 AI provider requests

| Path | Verified behavior |
|---|---|
| Fixed message (no `ai_instruction`) | **zero** provider calls; stored `action_snapshot` arguments execute verbatim |
| Dynamic single-action task | exactly **one** provider round per occurrence — prepare-ahead when it lands inside the 120 s horizon, otherwise at the boundary |
| Dynamic multi-action task | **was two** rounds: prepare-ahead generated content that `preparation_metadata` (one `PreparedAction`) could never store, then the boundary prepared again. Now **one** |
| Bio / Username static task | zero provider calls |
| Bio / Username dynamic task | one provider round per occurrence (unchanged; explicitly requested generation is preserved) |

`ground_ai_instruction` drops a model-supplied instruction when the owner's
request authorizes no generation, so a fixed "write hello every 4 minutes"
request stays static. The Glass wizard stores fixed content in STATIC mode
(no instruction) and dynamic content in AI mode (`text: ""` + instruction).

### 1.2 Database requests (Supabase/PostgREST)

One successful single-action occurrence previously issued **16** requests
(10 reads, 6 writes). The confirmed redundancies:

1. `create_occurrence` re-read the `ai_tasks` row the scheduler had just loaded.
2. `claim_occurrence` re-read the occurrence the caller had just created.
3. The coordinator re-read the task (retained — it resolves the trusted
   destination and the instruction).
4. `_persist_runs` wrote a per-action record before AND after the only action.
5. Terminal `transition_occurrence` re-read a row it had just claimed.
6. `advance_next_run` re-read the task it already held.
7. `TaskOutcomeNotifier` read the occurrence and task even when
   `notify_on_outcome` was absent (the default), where it could only no-op.

The multi-action AI path additionally paid a provider round whose result was
discarded (see §1.1).

### 1.3 Necessary requests retained

`list_due_tasks`, the occurrence idempotency read, the claim CAS write, the
coordinator's one task read, terminal/retry/park writes, the next-run CAS
write, recovery queries, the event dispatcher's one `list_event_tasks` per
event, and the scheduler's 60 s wake queries. Removing any of these would
weaken duplicate prevention, restart recovery or task-definition freshness.

### 1.4 Deliberately not changed

The 60-second poll ceiling is retained: `next_run_hint` already shortens the
sleep to the nearest boundary, and raising the cap would delay a newly created
task (no wake signal), a `waiting_answer` resume, or a `retry_pending` backoff.
The event dispatcher is a different subsystem and was not modified.

---

## 2. Implemented changes

### `backend/ai/database/task_repository.py`

- `create_occurrence(..., *, task=None)` accepts the task the caller already
  loaded. The task's id/owner are proven against the occurrence payload; a
  mismatch raises `ValueError`. The database foreign key and the
  `(task_id, occurrence_key)` uniqueness/idempotency read are unchanged.
- `claim_occurrence(..., *, occurrence=None)` accepts the caller's snapshot.
  The CAS update still filters on `status = occurrence.status`, so a row moved
  by another writer loses exactly as before. `claimed_at` is preserved from
  the snapshot.
- `transition_occurrence(..., *, current=None, **updates)` accepts the current
  row. Transition validation, immutable-field rejection, merged-payload
  validation and the `status = current.status` CAS predicate are unchanged.
- `update_task(..., *, current=None)` and `advance_next_run(..., *, current=None)`
  accept the already-loaded task. The update still filters on
  `version = expected_version`; a stale snapshot returns `None` without a
  write. Task validation still runs on the merged definition.
- The same optional arguments are implemented on the in-memory repository and
  the abstract interface. The degraded Supabase fallback is called without
  them, so it re-reads its own row exactly as before.
- Two small guards (`_matching_task`, `_matching_occurrence`) reject a
  caller-supplied record that does not belong to the addressed owner/task/key.

### `backend/ai/task_scheduler.py`

- `_process_due_task` passes its already-loaded task to `create_occurrence`
  and `advance_next_run`, and `_execute_claimed` passes its occurrence to
  `claim_occurrence`.
- `_notify_outcome` skips the notifier when the loaded definition has no
  `notify_on_outcome: true`; an opted-in task is still re-verified by the
  notifier against persisted state.
- `_prepare_next_ahead` does not create or prepare a future occurrence for a
  multi-action task, whose ahead-of-time result the one-action metadata column
  cannot store.

### `backend/ai/task_execution.py`

- `TaskExecutionCoordinator.execute` passes its claimed occurrence as
  `current` to terminal, retry, wait-park and question-park transitions.
- `_execute_chain` writes the per-action run record only for multi-action
  chains. For a single action, the durable claim already records `running` and
  the terminal/retry/failure write carries the complete run record, so the
  three intermediate round trips added no recovery guarantee.
- `prepare_ahead` returns `None` for a multi-action occurrence **before** any
  provider call; single-action preparation and persistence are unchanged.
- Dynamic generation, prepared-action revalidation against the task version,
  content policy, question/wait/branch handling and result delivery are
  unchanged.

### `tests/test_task_request_efficiency.py` (new, 12 tests)

Real scheduler/coordinator/executor paths, plus the real
`SupabaseTaskRepository` against a transport double that records every
PostgREST builder execution.

| Test | Proves |
|---|---|
| fixed message task | zero provider rounds, exactly one Telegram send, terminal `succeeded` with the action record |
| dynamic AI task | still generates, exactly once at the boundary |
| multi-action prepare-ahead | no provider round is spent |
| single-action prepare-ahead | still prepares and persists |
| create occurrence with loaded task | no `ai_tasks` re-read |
| claim with snapshot | one CAS update, `status` predicate present |
| terminal transition with snapshot | one CAS update, `status` predicate present |
| advance with loaded task | one CAS update, `version` predicate present |
| stale advance snapshot | refused with no write |
| edit after preparation | stale prepared content is rejected and regenerated from the edited definition |
| full single-action run | one task read, one claim, one transition; send once |
| scheduler reload | no replay, boundary advanced, occurrence still `succeeded` |

### Documentation

- `INVESTIGATION.md`: new verified diagnosis at the top; the prior forensic
  bandwidth audit is preserved below it.
- `ROADMAP.md`: this delivery recorded as implemented/offline-tested.
- This report replaces the previous accumulated report in full; earlier
  delivery evidence remains in Git history.

---

## 3. Request accounting

Source-derived counts for one successful single-action occurrence on the
Supabase repository (one HTTP request per builder `.execute()`):

| Case | Before | After |
|---|---:|---:|
| DB requests per occurrence | 16 | **6** |
| DB requests per 4-minute cycle (including the retained 3/min wake) | ~28 | **~18** |
| AI provider calls — fixed message | 0 | 0 |
| AI provider calls — dynamic single action | 1 | 1 |
| AI provider calls — dynamic multi-action | 2 | **1** |
| Telegram sends — fixed message | 1 | 1 |

The remaining six occurrence requests are: occurrence idempotency read,
occurrence insert, claim CAS write, coordinator task read, terminal CAS write,
and next-run CAS write. Every one is required for the guarantees below.

---

## 4. Persistence guarantees (unchanged)

- **Task definitions remain durable.** Creation, editing, enable/disable,
  deletion and version bumps still go through the repository; no cache or
  in-memory definition is consulted. The scheduler re-reads due tasks every
  wake, and a stale `advance_next_run` snapshot loses its CAS.
- **Action snapshots remain durable.** `create_occurrence` stores the task's
  `actions` list and `definition_version`; execution reads only that snapshot.
  The idempotency read returns the existing occurrence (including a terminal
  or pre-created one) instead of inserting a duplicate.
- **Occurrence state and history remain durable.** Claim CAS, terminal
  success/failure, `retry_pending`/`retry_at`, `attempt`, `waiting_answer`,
  per-action run records, result/error metadata and `finished_at` are written
  by the same transitions as before.
- **Crash recovery is unchanged.** A `running` occurrence is resolved as
  `restart_side_effect_uncertain`; it is never replayed. A future `claimed`
  occurrence pre-created by prepare-ahead is left for its boundary.
- **Single-action write reduction cannot duplicate a side effect.** The claim
  already persisted `running`; a crash after the Telegram call still resolves
  through the uncertain-failure path, not a retry. A retryable failure still
  writes its failure record and attempt count. Multi-action chains keep every
  per-action write.
- **Duplicate execution remains impossible through the claim CAS**, including
  with concurrent schedulers, because every claim still filters on the
  persisted status.
- **Task edits cannot execute a stale occurrence.** The edit path already
  discards future unstarted occurrences; prepared actions are revalidated
  against the current definition version; `advance_next_run` is CAS-guarded.

---

## 5. Tests and exact results

Environment: `/workspace/chats/3ac6db55494250a4a63f4039/.venv/taskenv/bin/python`
(Python 3.12), run from the delivery worktree at base `b8f99af`.

```
pytest tests/test_task_request_efficiency.py
→ 12 passed

pytest tests/test_task_request_efficiency.py tests/test_task_send_execution.py \
  tests/test_task_ai_preparation.py tests/test_task_prepare_ahead.py \
  tests/test_task_scheduler.py tests/test_task_restart_recovery.py \
  tests/test_task_repository.py tests/test_stage16.py \
  tests/test_task_action_chains.py tests/test_task_durable_wait.py \
  tests/test_task_durable_answer.py tests/test_task_conditional_branches.py \
  tests/test_task_hardening.py
→ 329 passed, 1 failed

pytest -q            (full suite)
→ 8182 passed, 27 skipped, 5 failed (155.9 s)
```

Failures — all five are pre-existing and unrelated:

1. `test_database_architecture_doc.py::test_every_migration_file_is_classified_in_the_audit_section`
2. `test_database_setup_order.py::test_the_audited_order_is_recorded_in_the_audit_table`
3. `test_private_message_db_security.py::test_the_documented_counts_match_the_repository`
4. `test_task_scheduler.py::test_recovered_interrupted_occurrence_is_picked_up_by_run_once`
   — its fixture is dated 2026-09-10 and the interval-advance bound is exceeded
   by the current clock.
5. `test_outbound_bandwidth_policy.py::test_utc_month_rollover_ignores_the_previous_month_floor`
   — date-sensitive (written for a November fixture, today is 2026-12-02).

Failure 5 was reproduced standalone on the untouched base `b8f99af` in a
temporary worktree (`1 failed`); failures 1–4 were already the recorded
baseline failures. None touches the files changed here.

```
python -m py_compile backend/ai/task_scheduler.py \
  backend/ai/task_execution.py backend/ai/database/task_repository.py
→ exit 0

git diff --check
→ exit 0
```

---

## 6. Not verified live

- No real scheduled occurrence was executed against Telegram.
- No live Supabase/PostgREST request was issued; request counts are the
  repository's HTTP builder calls, not measured server-side traffic.
- No live AI provider was called for a dynamic task.
- The Render deployment, if any, was not inspected and this commit is not
  claimed to be deployed.
- The 60-second wake traffic and the event dispatcher's per-event query are
  unchanged and were not profiled live.

---

## 7. Git delivery

- Base: `b8f99af` on `main`.
- One commit on `freebuff/recurring-requests`, pushed to `origin/main` without
  force. The exact SHA and the remote `origin/main` HEAD are verified after the
  push with `git fetch origin`, `git rev-parse origin/main` and
  `git merge-base --is-ancestor <sha> origin/main`.
- The pre-existing uncommitted Intelligent Reaction work in the main chat
  worktree was not staged, committed, stashed or modified; this delivery was
  built in a separate linked worktree from `main`.

## 8. Scope boundaries respected

No schema, migration or SQL change; no direct Supabase modification; no second
scheduler, worker, loop, executor or Telegram client; no in-memory replacement
for task persistence; no change to `RuntimeSupervisor`, `ProviderManager`,
Dispatcher, `ToolRegistry`/`ToolExecutor` ownership, the bandwidth governor or
the egress attribution layer; no unrelated refactor.
