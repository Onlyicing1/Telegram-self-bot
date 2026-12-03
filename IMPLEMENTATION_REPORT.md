# Implementation Report — LifeOS delivery log

**Latest delivery:** Supabase egress-quota restriction breaker (2026-12-03).
Earlier deliveries are preserved verbatim below.

---

# Supabase egress-quota restriction breaker (2026-12-03)

**Base:** `origin/main` `7ad2476`
**Status:** **IMPLEMENTED · TESTED OFFLINE (mock transport) · NOT LIVE VERIFIED ·
NOT DEPLOYED.**

No SQL was executed, no Supabase schema, row or setting was changed, no Render
configuration or environment variable was touched, and no live Supabase,
Telegram, Render or provider request was made from this workspace.

## 1. Root cause

After Supabase answered `exceed_egress_quota`, the application kept issuing one
`ai_tasks` event-task query per incoming Telegram message: 58,423 attempts,
58,298 failed, in 145 minutes (99.8% failure). The dispatcher queries before it
knows whether any event task exists, and no failure state existed to stop it.

## 2. Why the existing negative cache failed

The cache only stores a **confirmed healthy empty** answer and is explicitly not
consulted while the repository is degraded. The first refusal set
`fallback_active = True`, and only a successful durable operation clears that
flag — impossible while the project refuses everything. The local-resource
cooldown that also suppresses retries is armed only for local OS errnos, never
for a provider refusal. The cache was therefore empty and bypassed for the whole
episode; the missing piece was a failure state, not a longer TTL. (Full source
walk: `INVESTIGATION.md` Part 5 §5.3.)

## 3. Implemented changes

| File | Change |
|---|---|
| `backend/db/restriction.py` *(new)* | The one process-wide breaker: explicit marker detection, bounded window (60 s → 900 s cap), fail-fast admission, one recovery probe, bounded state, snapshot/reset for tests |
| `backend/db/transport.py` | `HTTP1Session.send` admits/observes every PostgREST request — covers the `asyncio.to_thread` callers too |
| `backend/db/client.py` | `run_sync_db` refuses before dispatch; `_timed_db_call` refuses a queued worker and records a restriction in the worker; a successful round trip clears the state |
| `backend/ai/database/task_repository.py` | `FALLBACK_REASON_RESTRICTED`; `_classify_degradation` recognises the marker; one warning per episode; no local cooldown for a restriction |
| `backend/ai/task_management_interface.py` | Truthful degraded note for a quota restriction (never "Supabase unavailable") |
| `tests/test_supabase_quota_restriction.py` *(new, 17 tests)* | Detection, storm suppression, concurrency, shared boundaries, fallback, recovery, cache correctness, cooldown/probe semantics |
| `tests/conftest.py` | Autouse reset of the process-global breaker between tests |

Not changed: the event handler registration, the dispatcher, the trigger
matcher, the scheduler and its cadence, occurrence creation/claim/CAS, the 30 s
negative cache and its invalidation, the in-memory fallback semantics, the
schema, and every environment variable. No second scheduler, executor,
repository, client or update loop was added.

## 4. Behaviour verified through mocks/unit tests

| Requirement | Test |
|---|---|
| Repeated lookups after a confirmed restriction do not query per event | `test_repeated_events_after_a_quota_restriction_issue_one_request` (25 events, 1 request, 1 warning) |
| Concurrent callers cannot create a storm | `test_concurrent_events_are_bounded_by_the_dispatch_pool` (30 tasks ≤ pool width, second wave 0) |
| The negative cache still works for durable empty results | `test_an_empty_durable_read_after_recovery_backs_the_negative_cache` |
| Ordinary transient failures are not cached and keep being attempted | `test_an_ordinary_failure_keeps_the_existing_semantics`, `test_only_the_providers_own_marker_is_a_restriction` |
| The in-memory fallback still serves tasks | `test_the_in_memory_fallback_still_serves_tasks_during_a_restriction` |
| A restriction is never a successful empty answer | same test group: `_event_empty_until == {}`, `fallback_active` true, reason `restricted` |
| A successful later probe restores normal operation | `test_a_successful_probe_restores_visibility_and_the_negative_cache` |
| Scheduler and other repository reads share the boundary | `test_the_scheduler_and_task_reads_share_the_same_boundary` |
| The transport boundary (to_thread callers) suppresses and recovers | `test_the_shared_transport_detects_and_suppresses`, `test_a_normal_response_from_the_transport_clears_the_restriction` |
| One probe, bounded escalation, no straggler recovery | `test_the_window_fails_fast_and_admits_exactly_one_probe`, `test_a_refused_probe_escalates_but_stays_bounded`, `test_a_probe_failure_without_a_restriction_rearms_the_same_window`, `test_a_straggler_success_never_clears_an_open_window`, `test_the_probe_slot_is_released_after_a_successful_probe` |
| The degraded surface names the restriction | `test_the_degraded_note_names_the_restriction_not_an_outage` |

Existing suites that exercise the touched paths and still pass unchanged:
`test_task_event_negative_cache.py`, `test_task_fallback_cooldown.py`,
`test_task_fallback_classification.py`, `test_external_call_efficiency.py`,
`test_task_request_optimizations.py`, `test_task_repository.py`, and the
task/todo/taskloom set (1,166 passed).

## 5. Tests executed — exact results

| Check | Result |
|---|---|
| `pytest tests/test_supabase_quota_restriction.py` | **17 passed** |
| Focused set (new file + negative cache + fallback cooldown/classification + external-call efficiency + request optimizations + repository + scheduler) | **117 passed, 1 failed** — the known pre-existing `test_task_scheduler.py::test_recovered_interrupted_occurrence_is_picked_up_by_run_once` |
| All `tests/test_task*.py tests/test_todo*.py tests/test_taskloom*.py` | **1,166 passed, 1 failed** — the same known failure |
| Full suite | **8,262 passed, 27 skipped, 7 failed** |
| `python -m compileall` (changed modules and tests) | exit 0 |
| `git diff --check` | clean |

The seven full-suite failures: six are the pre-existing failures recorded by the
previous delivery (`test_database_architecture_doc`,
`test_database_setup_order`, `test_outbound_bandwidth_policy` month rollover,
`test_private_message_db_security`, `test_render_bandwidth_sources_diagnostic`
six-hour bound on a fresh VM, `test_task_scheduler` recovery). The seventh,
`test_40_usage_read_side.py::test_daily_usage_read`, is wall-clock dependent and
was run at **01:05 UTC**: it places a usage record 26 hours back and asserts it
falls in "yesterday", which is only true after 02:00 UTC. It is untouched by
this change (the usage repository is not in the diff) and is reported here as an
environmental failure, not a regression.

## 6. Not verified against live Supabase

- No real restriction response was received: detection is exercised with the
  exact `postgrest.APIError` shape and with a real `HTTP1Session.send` against a
  fake `httpx` send.
- No live recovery was performed, and no Render bandwidth, request count or
  latency was measured.
- The request counts in `INVESTIGATION.md` Part 5 §5.7 are counts on the real
  code paths with a counter transport; they are not production measurements.

## 7. Expected recovery behaviour

When the project stops refusing requests, the next probe (at most 15 minutes
after the previous one) gets a non-restriction response, the breaker clears, and
the next event issues one ordinary query. If it returns rows they are dispatched
normally; if it returns none the 30 s negative window is restored. A restart
costs one refused request and then re-opens the window.

## 8. Remaining limitations

- The breaker is process-local; a second process/replica keeps its own window.
  This bot is a single process.
- Supabase Storage uses a separate supabase-py session and is not covered; no
  Storage operation appeared in the recorded storm.
- The 60 s/900 s schedule is an engineering choice, not a tuned value.
- A restriction starting inside a valid 30 s negative window is observed at the
  next post-TTL query (one request), as before.
- Nothing here establishes why the egress quota was consumed.

## 9. Next project step

Deploy, then re-read the five-minute `[RENDER_EGRESS]` lines during the next
restriction. Expect one `task_event_query` and no per-message call-site growth;
if the quota is restored, confirm a probe clears the state and that the
`TASK_FALLBACK` warnings appear once per episode rather than once per event.

---

# Prior deliveries (preserved verbatim)

# Implementation Report — Recurring-task request efficiency (2026-12-02)

**Base:** `main` `cac17e3` (2026-12-02), integrated by merge before delivery.
This delivery extends the R1–R3 hot-path work (`8e0b974`) and does not revert
or duplicate it.
**Branch:** `freebuff/recurring-requests`
**Status:** **IMPLEMENTED · TESTED OFFLINE · NOT LIVE VERIFIED.**

No SQL was executed, no Supabase schema or row was modified, and no live
Telegram, AI-provider, Supabase or Render request was made from this workspace.
Every request count below is derived from the source call graph and exercised
with transport doubles; it is not a production measurement.

---

## Event-task negative cache — follow-up (2026-12-02)

**Status:** IMPLEMENTED · TESTED OFFLINE · NOT LIVE VERIFIED.

### Root cause

`backend/bot/handlers/task_events.py` registers `events.NewMessage()` without a
directional filter and, after the private-message gate and the answer resolver,
always calls `TaskEventDispatcher.handle_event`. The dispatcher called
`repository.list_event_tasks(owner_id, 20)` before knowing whether any
event-triggered task existed, so every incoming Telegram message issued one
PostgREST request (`task_event_query`) that usually returned zero rows.

### Implementation (one file)

`backend/ai/database/task_repository.py`, `SupabaseTaskRepository` only:

- `list_event_tasks` consults an owner-scoped negative entry before querying.
  The entry is stored only after a durable query returned zero rows, never for
  a non-empty answer and never for a fallback/memory result.
- Entry: monotonic deadline (30 s TTL), maximum 32 owners; expired entries are
  pruned and the oldest evicted, so arbitrary owner ids cannot grow it.
- The entry is not consulted while `fallback_active` or inside the existing
  local-resource cooldown, so degradation and outage classification are
  unchanged and a failure never creates an entry.
- Write-through invalidation on every successful `create_task` (durable and
  fallback), every successful `update_task` (definition, schedule type, status,
  pause/resume; `transition_task` delegates here), and a real `delete_task`
  removal. Not-found/stale CAS results and validation failures do not
  invalidate.
- A generation counter captured at query start is re-checked before storing an
  empty result; any intervening invalidation discards the stale fill.

No schema, scheduler, event registration, trigger matcher, coordinator,
executor, notification or answer path changed.

### Request counts (transport doubles)

| Scenario | Before | After |
|---|---|---|
| 6 messages, no active event task | 6 | **1** |
| Message inside the 30 s window | 1 | **0** |
| First message after expiry | 1 | **1** |
| ≥1 active event task | 1 | **1** (negative-only; rows never cached) |
| Immediately after create/resume/schedule change/delete | 1 | **1** (invalidated) |
| Inside local-resource cooldown | 0 durable attempts | **0** (unchanged) |
| Genuine store failure | 1 attempt per event | **1 per event** (unchanged) |

These are request counts, not bytes; no bandwidth reduction is claimed or
measured.

### Tests

New `tests/test_task_event_negative_cache.py` (13 tests) asserts the
`task_event_query` call-site label count on the real repository with the
existing memory fallback: repeated empty events, expiry, non-empty never
cached, creation/pause/resume/schedule-change/deletion visibility, failed
validation and stale CAS not invalidating, concurrent fill vs creation
discarded, owner isolation, 32-owner bound, and uncached genuine failures.
`tests/test_external_call_efficiency.py` keeps its dispatcher contract (one
repository call per event, never per task) and its table now records the
negative window.

Focused: 60 passed (`negative cache`, `fallback cooldown`,
`external call efficiency`, `request optimizations`); all task/todo/event files:
**1081 passed, 1 failed** (the scheduler test below).
Full suite: **8247 passed, 27 skipped, 6 failed**. All six failures reproduce
unchanged on the untouched baseline commit `73fd17a` in a detached worktree:
`test_database_architecture_doc.py::test_every_migration_file_is_classified_in_the_audit_section`,
`test_database_setup_order.py::test_the_audited_order_is_recorded_in_the_audit_table`,
`test_outbound_bandwidth_policy.py::test_utc_month_rollover_ignores_the_previous_month_floor`,
`test_private_message_db_security.py::test_the_documented_counts_match_the_repository`,
`test_render_bandwidth_sources_diagnostic.py::test_maybe_run_is_bounded_to_six_hours`,
`test_task_scheduler.py::test_recovered_interrupted_occurrence_is_picked_up_by_run_once`.

### Not verified

No live Supabase, Telegram, Render or provider request was made; no byte
saving, PostgREST latency or Render metric was measured. The 30 s TTL is a
bounded engineering choice. Cross-process/cross-replica writes are not
invalidated by this process (single-process bot; bounded by the TTL), and an
outage beginning inside a valid window is first observed at the next post-TTL
query. Detail: `INVESTIGATION.md` §6 and `ROADMAP.md`.

---

## 1. Outcome

One successful single-action occurrence on the Supabase repository drops from
**13 to 6** PostgREST requests (notifications off; **14 → 7** with them on) on
top of the R1–R3 baseline. Measured against the pre-R1–R3 code that is
**16 → 6** (off) and **16 → 7** (on). A dynamic multi-action AI occurrence
drops from **2 to 1** provider rounds. Fixed messages remain provider-free and
still send through the registered `send_message` tool; static Bio and Username
tasks are unchanged.

## 2. Verified diagnosis

- **Fixed message:** `TaskExecutionCoordinator` authorizes generation only when
  the persisted task has a non-empty `ai_instruction`. A fixed message has
  none, so its stored `action_snapshot` arguments execute verbatim — zero
  provider calls before and after.
- **Dynamic single action:** one provider round per occurrence, prepared ahead
  inside the 120 s horizon or at the boundary. Unchanged.
- **Dynamic multi-action:** `prepare_ahead` generated content that
  `preparation_metadata` (one `PreparedAction`) could never store, then the
  boundary prepared again. Now the ahead-of-time round is skipped, so one round
  per occurrence.
- **Database:** at `cac17e3`, four remaining redundancies were confirmed:
  `create_occurrence` re-read `ai_tasks`; `claim_occurrence` re-read the
  occurrence; `transition_occurrence` re-read it again; and a single-action
  chain wrote the per-action run record before and after its only action.
  R2 (notifier opt-out) and R3 (one-write advance) were already upstream.
- **Wake loop:** 3 queries per wake remain, deliberately (see §5).

## 3. Implemented changes

### `backend/ai/database/task_repository.py`

- `create_occurrence(..., *, task=None)` uses the task the scheduler already
  loaded. The task's id/owner are proven against the occurrence payload
  (`_matching_task`); a mismatch raises `ValueError`. The database foreign key
  and the `(task_id, occurrence_key)` idempotency read are unchanged.
- `claim_occurrence(..., *, occurrence=None)` uses the caller's snapshot. The
  CAS update still filters on `status = occurrence.status`, so a row moved by
  another writer loses exactly as before; `claimed_at` is preserved.
- `transition_occurrence(..., *, current=None, **updates)` uses the current
  row. Transition validation, immutable-field rejection, payload validation and
  the `status = current.status` CAS predicate are unchanged.
- Both the in-memory and Supabase implementations take the same optional
  arguments; the abstract interface is updated. The degraded fallback is called
  without them, so it re-reads its own row exactly as before.
- `update_task` and `advance_next_run` are **not** changed here; upstream R3's
  one-write advance is kept as-is.

### `backend/ai/task_scheduler.py`

- `_process_due_task` passes its loaded task to `create_occurrence`, and
  `_execute_claimed` passes its occurrence to `claim_occurrence`.
- The outcome notifier keeps upstream R2: the due row is passed to
  `notify_persisted`, which proves opt-out without reads.
- `_prepare_next_ahead` does not create or prepare a future occurrence for a
  multi-action task.

### `backend/ai/task_execution.py`

- `TaskExecutionCoordinator.execute` passes its claimed occurrence as `current`
  to terminal, retry, wait-park and question-park transitions.
- `_execute_chain` writes the per-action run record only for multi-action
  chains. For one action, the durable claim already records `running` and the
  terminal/retry/failure write carries the complete run record.
- `prepare_ahead` returns `None` for a multi-action occurrence **before** any
  provider call; single-action preparation and persistence are unchanged.
- Dynamic generation, prepared-action revalidation against the task version,
  content policy, question/wait/branch handling and result delivery are
  unchanged.

### `tests/test_task_request_efficiency.py` (new, 10 tests)

Real scheduler/coordinator/executor paths plus the real
`SupabaseTaskRepository` against a transport double recording every PostgREST
builder execution:

| Test | Proves |
|---|---|
| fixed message task | zero provider rounds, one Telegram send, terminal `succeeded` with the action record |
| dynamic AI task | still generates, exactly once at the boundary |
| multi-action prepare-ahead | no provider round is spent |
| single-action prepare-ahead | still prepares and persists |
| edit after preparation | stale prepared content is rejected and regenerated from the edited definition |
| create occurrence with loaded task | no `ai_tasks` re-read |
| claim with snapshot | one CAS update, `status` predicate present |
| terminal transition with snapshot | one CAS update, `status` predicate present |
| full single-action run | one task read, one claim, one transition; send once |
| scheduler reload | no replay, boundary advanced, occurrence still `succeeded` |

`tests/test_task_request_optimizations.py` (upstream R1–R3) needed one
mechanical update: its `_ClaimRepo` fake now accepts the optional `occurrence`
keyword the scheduler passes. No assertion was changed.

### Documentation

- `INVESTIGATION.md`: verified diagnosis at the top; the prior bandwidth
  investigation is preserved below it.
- `ROADMAP.md`: B6 follow-up records this second pass.
- This report replaces the previous file in full; earlier delivery reports
  remain in Git history.

## 4. Tests and exact results

Environment: `/workspace/chats/3ac6db55494250a4a63f4039/.venv/taskenv/bin/python`
(Python 3.12), run from the delivery worktree after merging `cac17e3`.

```
pytest tests/test_task_request_efficiency.py
→ 10 passed

pytest tests/test_task_request_optimizations.py tests/test_task_request_efficiency.py \
  tests/test_task_send_execution.py tests/test_task_ai_preparation.py \
  tests/test_task_prepare_ahead.py tests/test_task_scheduler.py \
  tests/test_task_restart_recovery.py tests/test_task_repository.py \
  tests/test_stage16.py tests/test_task_action_chains.py \
  tests/test_task_durable_wait.py tests/test_task_durable_answer.py \
  tests/test_task_conditional_branches.py tests/test_task_hardening.py
→ 356 passed, 1 failed

pytest -q            (full suite)
→ 8234 passed, 27 skipped, 6 failed (171.6 s)
```

Failures — all six are pre-existing and unrelated:

1. `test_database_architecture_doc.py::test_every_migration_file_is_classified_in_the_audit_section`
2. `test_database_setup_order.py::test_the_audited_order_is_recorded_in_the_audit_table`
3. `test_private_message_db_security.py::test_the_documented_counts_match_the_repository`
4. `test_task_scheduler.py::test_recovered_interrupted_occurrence_is_picked_up_by_run_once`
   — its fixture is dated 2026-09-10 and the interval-advance bound is exceeded
   by the current clock.
5. `test_outbound_bandwidth_policy.py::test_utc_month_rollover_ignores_the_previous_month_floor`
   — date-sensitive (written for a November fixture, today is 2026-12-02).
6. `test_render_bandwidth_sources_diagnostic.py::test_maybe_run_is_bounded_to_six_hours`
   — reproduced standalone at untouched `cac17e3` in a temporary worktree.

```
python -m compileall -q backend
→ exit 0

git diff --check
→ exit 0
```

## 5. Deliberately retained

The 60-second scheduler wake ceiling is unchanged: `next_run_hint` shortens the
sleep to the nearest boundary, and raising the cap would delay a newly created
task (no wake signal), a `waiting_answer` resume, or a `retry_pending` backoff.
The event dispatcher's one `list_event_tasks` per event is a different
subsystem and was not touched. No cache, second scheduler, worker, loop or
in-memory task authority was introduced.

## 6. Persistence guarantees (unchanged)

- **Task definitions remain durable.** Creation, editing, enable/disable,
  deletion and version bumps still go through the repository; the scheduler
  re-reads due tasks every wake, and a stale advance snapshot loses its CAS.
- **Action snapshots remain durable.** `create_occurrence` stores the task's
  `actions` and `definition_version`; execution reads only that snapshot. The
  idempotency read returns an existing occurrence instead of inserting a
  duplicate.
- **Occurrence state and history remain durable.** Claim CAS, terminal
  success/failure, `retry_pending`/`retry_at`, `attempt`, `waiting_answer`,
  per-action run records, result/error metadata and `finished_at` are written by
  the same transitions as before.
- **Crash recovery is unchanged.** A `running` occurrence is resolved as
  `restart_side_effect_uncertain` and never replayed; a pre-created future
  occurrence is left for its boundary.
- **Single-action write reduction cannot duplicate a side effect.** The claim
  already persisted `running`; a crash after the Telegram call still resolves
  through the uncertain-failure path, not a retry, and a retryable failure
  still writes its failure record and attempt count. Multi-action chains keep
  every per-action write.
- **Duplicate execution remains impossible through the claim CAS**, including
  with concurrent schedulers, because every claim still filters on the
  persisted status.
- **Task edits cannot execute a stale occurrence.** The edit path discards
  future unstarted occurrences; prepared actions are revalidated against the
  current definition version; the boundary advance is CAS-guarded.

## 7. Not verified live

- No real scheduled occurrence was executed against Telegram.
- No live Supabase/PostgREST request was issued; counts are builder calls, not
  measured server-side traffic.
- No live AI provider was called for a dynamic task.
- The Render deployment was not inspected; this commit is not claimed deployed.
- The 60-second wake traffic and the event dispatcher were not profiled live.

## 8. Git delivery

- Feature commit `710ec03` on `freebuff/recurring-requests`, then a merge of
  `cac17e3`; the merge commit carries this report.
- Pushed to `origin/main` without force; the remote HEAD is verified after the
  push with `git fetch`, `git rev-parse origin/main` and
  `git merge-base --is-ancestor`.
- The pre-existing uncommitted Intelligent Reaction work in the main chat
  worktree was not staged, committed, stashed or modified; this delivery was
  built in a separate linked worktree.

## 9. Scope boundaries respected

No schema, migration or SQL change; no direct Supabase modification; no second
scheduler/worker/loop/executor; no in-memory replacement for task persistence;
no change to `RuntimeSupervisor`, `ProviderManager`, Dispatcher,
`ToolRegistry`/`ToolExecutor` ownership, the bandwidth governor, the egress
attribution layer or the event-task query; no rebase or force-push.
