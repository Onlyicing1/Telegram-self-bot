# Implementation Report — Model Tester and Scheduler reliability fixes

**Date:** 2026-12-09

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), `main`

**Starting HEAD:** `cac17e330b1627b66cd4bd0bb24098c2bdfa5a1b`
(`feat(observability): attribute idle Render traffic by call site and update type`)

**Fix commit:** `adfdc6446aa549d01a9b71b1f28df649917e7e02`

**Final pushed commit (merge with `origin/main`):** `407ca9ce2cde26c7e4e95135a5c068ecd9ea4a60`

**Status:** implemented, validated offline, committed and pushed to `origin/main`.
**No live Render, Telegram, Supabase or OpenRouter verification was performed.**
No deployment, environment-variable change, SQL statement or production-data
change was made. Both existing Git stashes were left untouched.

This report replaces the previous contents. Earlier delivery reports (the
Bandwidth panel redesign, emergency egress containment, optional traffic
controls and the idle Render investigation) are superseded as delivery records;
their evidence and uncertainty remain in `INVESTIGATION.md`, which this change
did not modify.

---

## 1. What was wrong

Two independent defects were found and fixed. Neither adds a second scheduler,
executor, provider manager or Telegram update loop.

### 1.1 Scheduler could poll every second on an unadvanceable interval

`backend/ai/scheduling.py::advance_interval` walked an interval one step at a
time and raised `ScheduleError("interval advancement exceeded bound")` after
1000 steps. `TaskScheduler._process_due_task` catches that error, logs
`Task <id> was not scheduled: interval advancement exceeded bound`, and returns
without advancing the task. The task therefore stays due. The old
`_sleep_seconds` then saw a past `next_run_at` hint and returned
`MIN_WAKE_SECONDS` (1 s), so the loop repeated the same two Supabase reads and
the same warning every second.

### 1.2 Model Tester fanned out one task per model and did not stop after 401

`backend/ai/model_tester.py` is the only code path that creates one provider
instance per model. It serves the Test Modules panel and
`POST /api/ai/test-models`, tests every chat provider, and calls
`ProviderFactory.create_provider(...)` plus `provider.chat(...)` directly, so it
bypasses `ProviderManager` and produces no `AI_PROVIDER_ATTEMPT` /
`AI_RESULT` lines.

The old runner created one `asyncio` task per target before waiting, and every
model was still contacted after the first 401. The first 401 was classified
`AUTH_ERROR`, but the remaining models were not short-circuited, so one rejected
credential produced one request per model.

---

## 2. Changes

### `backend/ai/scheduling.py`

* `advance_interval` computes the next boundary with one integer division and
  one multiplication instead of a 1000-step loop, so a long-overdue interval
  advances in constant time. It still returns the FIRST boundary strictly after
  the reference, so no legitimate occurrence is skipped.
* `max_steps` is kept only for a caller that explicitly asks for a bound; the
  scheduler passes none, because a valid positive interval always has a finite
  next boundary.
* An `OverflowError` while multiplying a pathologically large interval becomes
  `ScheduleError("interval advancement overflowed")` instead of an uncaught
  error.
* `next_occurrence` reuses the same calculation for interval schedules.

### `backend/ai/task_scheduler.py`

* `_sleep_seconds` returns the normal `WAKE_INTERVAL_SECONDS` (60 s) poll
  ceiling when the repository hint is already in the past. A task that cannot
  advance is retried at the poll ceiling, not continuously. A zero or invalid
  interval is rejected by `parse_schedule`, so it cannot create a one-second
  loop either.
* No other scheduler behaviour changed: due-task creation, the claim CAS, the
  retry path (`retry_at`), the recovery contract for interrupted occurrences,
  the sweep bounds and the pre-paration horizon are untouched.

### `backend/ai/model_tester.py`

* `_run_targets_bounded` runs a FIXED number of worker tasks
  (`_TEST_CONCURRENCY`, at least one) that pull targets from a shared index
  under a lock. It keeps the original target order in the result list, keeps
  the overall-timeout/partial semantics, and no longer creates one task per
  catalog model.
* `_run_test_with_semaphore` takes a per-run `auth_blocked` set. The check sits
  inside the semaphore slot, immediately before `test_single_model(...)` and
  therefore before `ProviderFactory.create_provider(...)`, with no `await`
  between the check and the call. A worker that acquires a slot after the
  failure is recorded skips the provider without constructing an instance.
* Requests already in flight when the first `AUTH_ERROR` arrives are bounded by
  `_TEST_CONCURRENCY`; they may finish and each may report its own
  `AUTH_ERROR`. No NEW request starts for that provider afterwards. Other
  providers keep being tested.
* `_auth_short_circuit_result` reports the skipped targets as
  `NOT_ATTEMPTED` with `error_type="auth_short_circuit"`. Deadline skips keep
  `error_type="not_attempted"`, and real failures keep their own status, so the
  three cases stay distinguishable.
* `_build_summary` adds `auth_short_circuit` and `deadline_not_attempted`
  counts beside the existing `not_attempted`, `tested` and `failed` keys (all
  legacy keys are preserved). `tested` still excludes `NOT_CONFIGURED`,
  `NOT_ATTEMPTED` and `NOT_TESTED`, so a skipped target is never reported as
  tested.
* `_unknown_error_result` keeps one crashing target from cancelling the run.
* Candidate-pool behaviour is unchanged: a partial run publishes nothing and
  only `AVAILABLE` results can enter the pool.

### Bounded launch instrumentation

This is the minimal instrumentation the missing historical evidence calls for.
It identifies a future Test Modules launch without recording anything sensitive.

* Each run generates a short `run_id` (`uuid4().hex[:12]`) and normalises its
  `source` to the fixed vocabulary `panel`, `http` or `unknown`. A caller
  string outside that set becomes `unknown`; it is never echoed.
* One `MODEL_TEST_RUN_START run_id=<id> source=<panel|http|unknown>` INFO line
  per run, then one
  `MODEL_TEST_COMPLETE run_id=... source=... targets= tested= failed=
  auth_skipped= deadline_skipped= partial= duration_s=` INFO line.
* No credential, token, URL, request header, chat id, message content or model
  output is logged. Counts and a random id only.
* The two entry points pass their source: `backend/web/app.py`
  (`source="http"`) and `backend/bot/handlers/ai_test_progress.py`
  (`source="panel"`).

---

## 3. Model Tester behaviour (verified by tests)

| Situation | Result |
|---|---|
| First `AUTH_ERROR` for a provider | Remaining targets of that provider are `NOT_ATTEMPTED` / `auth_short_circuit`, with NO provider instance created |
| Requests already in flight | Finish; bounded by `_TEST_CONCURRENCY` |
| Other providers | Still tested (`AVAILABLE` in the multi-worker test) |
| Deadline reached | Unreached targets are `NOT_ATTEMPTED` / `not_attempted`, `partial=True` |
| Real failure | Its own status (`INVALID_MODEL`, `RATE_LIMITED`, …) plus provider-attributed fields |
| Summary | `tested`, `failed`, `auth_short_circuit`, `deadline_not_attempted` are separate and add up |

---

## 4. Regression tests

New file `tests/test_request_storm_regressions.py` (9 tests):

| Test | Pins |
|---|---|
| `test_interval_advance_is_constant_time_for_a_long_overdue_task` | 30-day-overdue 900 s interval and a 1 µs interval, for `advance_interval` and `next_occurrence` |
| `test_long_overdue_interval_task_advances_once_without_spinning` | One execution, boundary moves past `BASE`, second `run_once` returns 0 |
| `test_past_boundary_hint_uses_the_poll_ceiling_not_one_second` | Past hint → `WAKE_INTERVAL_SECONDS` |
| `test_invalid_interval_does_not_create_a_one_second_poll` | Zero-second interval → 0 processed, poll ceiling |
| `test_auth_failure_short_circuits_remaining_models` | 1 worker: one call, one `AUTH_ERROR`, four `auth_short_circuit`; other provider still tested; summary counts |
| `test_auth_failure_bounds_in_flight_provider_creation` | 3 workers already active at the first 401: exactly 3 OpenRouter instances for 5 targets, 2 skipped with no instance, other provider tested |
| `test_model_tester_uses_a_fixed_number_of_worker_tasks` | 30 targets, peak concurrency exactly 3, all 30 results present and ordered |
| `test_launch_instrumentation_records_run_id_and_source` | Exactly one start and one complete line, shared run id, `source=http`, unknown values normalised |
| `test_summary_separates_auth_skips_from_deadline_skips` | `auth_error=1`, `auth_short_circuit=2`, `deadline_not_attempted=0`, `tested=1` |

`tests/test_model_tester.py` now also asserts that every `NOT_ATTEMPTED`
result of the overall-timeout test carries `error_type="not_attempted"`.

---

## 5. Validation results (exact)

1. Focused Model Tester + Scheduler + task-reliability suites
   (`test_request_storm_regressions.py`, `test_model_tester.py`,
   `test_task_scheduler.py`, `test_task_reliability_repair.py`,
   `test_model_candidate_pool.py`): **133 passed** (before the report change;
   131 before the two instrumentation tests were added).
2. Relevant task reliability suites are included in that run
   (`test_task_scheduler.py`, `test_task_reliability_repair.py`): all pass.
3. Full suite (`pytest -q tests`): **8234 passed, 27 skipped, 5 failed** in
   188 s.
4. `python3 -m compileall -q backend tests`: exit 0.
5. `git diff --check`: clean.

---

## 6. The five full-suite failures — verified classification

All five are **pre-existing and unrelated to this change**. Evidence: the same
five tests, by name, fail on a clean worktree of the starting commit
`cac17e3` (`git worktree add /tmp/basewt HEAD`, then the same pytest command):
**5 failed, 199 passed** — identical set. None of the five modules is touched by
this change.

| Test | Observed failure | Classification |
|---|---|---|
| `test_database_architecture_doc::test_every_migration_file_is_classified_in_the_audit_section` | `DATABASE_ARCHITECTURE.md` audit section does not classify every migration file | Pre-existing documentation drift in a file this change does not touch |
| `test_database_setup_order::test_the_audited_order_is_recorded_in_the_audit_table` | The audited migration order is not recorded in the audit table | Pre-existing documentation drift, same file |
| `test_outbound_bandwidth_policy::test_utc_month_rollover_ignores_the_previous_month_floor` | `assert 100 == 0`: the test hard-codes "next month", which is now the current month | Pre-existing date-dependent test artifact |
| `test_private_message_db_security::test_the_documented_counts_match_the_repository` | `assert 44 == 43`: the repository has one more migration file than the documented count | Pre-existing document/migration count drift |
| `test_render_bandwidth_sources_diagnostic::test_maybe_run_is_bounded_to_six_hours` | `result["ran"] is False` after `_last_run = 0.0`, because this fresh VM's `time.monotonic()` is below the six-hour interval | Pre-existing environment artifact |

They were not fixed: fixing them means editing unrelated documentation,
bandwidth policy tests and diagnostic code, which this task explicitly does not
cover. No assertion was weakened and no test was skipped.

---

## 7. Scheduler audit

* `advance_interval` is constant time for any positive interval; the previous
  bound error can no longer be produced by a valid interval.
* Zero or invalid intervals are rejected at `parse_schedule`; `run_once`
  processes nothing and `_sleep_seconds` returns the 60 s poll ceiling.
* Normal due-task execution, the claim CAS, `retry_at` retries, the recovery
  contract for interrupted occurrences and the pre-paration horizon are
  unchanged and still covered by the existing scheduler and task-reliability
  suites, which pass.
* The first-boundary-strictly-after-reference rule is preserved, so a
  legitimate occurrence is not skipped.
* No new scheduler, executor or Telegram update loop was added.

---

## 8. Historical attribution limitation — the 458 OpenRouter requests

The 458 `ProviderFactory: created provider 'openrouter'` requests are **not
conclusively attributed** to the Model Tester.

What the source proves:

* `backend/ai/model_tester.py` is the only code path that creates one provider
  instance per model and tests every chat provider, so it is the only
  identified path capable of producing that shape.
* That path did not stop after the first 401, which is consistent with a long
  run of one request per model.

What the source does NOT prove:

* That either entry point actually ran in the incident window. Uvicorn starts
  with `access_log=False`, `api_ai_test_models` logs only on exception,
  `_launch_test_run` writes no launch line, and the historical Render log is not
  in this workspace. No local request or access record was found.
* Which of the two entry points (panel or HTTP) was used — the new
  instrumentation only answers that for FUTURE runs.
* Why OpenRouter rejected the first request. For a non-empty key the adapter
  does send `Authorization: Bearer <key>`, so the credential, endpoint override
  or an intermediary remains a possible cause.

Therefore the 458 requests stay **source-level plausible, historically
unproven**. This report does not claim they are a proven historical cause.

`Task 34` from the same burst is likewise not attributable: the id comes from a
`TaskRecord` returned by `list_due_tasks`, so it was either a durable row
removed afterwards or a provisional in-memory row; the interval error returns
before any occurrence or AI action runs, so it cannot be the source of those
requests.

---

## 9. Delivery

* Files changed: `backend/ai/model_tester.py`, `backend/ai/scheduling.py`,
  `backend/ai/task_scheduler.py`, `backend/web/app.py`,
  `backend/bot/handlers/ai_test_progress.py`, `tests/test_model_tester.py`,
  `tests/test_request_storm_regressions.py` (new), `IMPLEMENTATION_REPORT.md`.
* Committed directly on `main` as `adfdc64` and pushed to `origin main` (no
  rebase, no force-push, no history rewrite).
* `origin/main` advanced to `bb6dde7` while this work was in progress, so it was
  integrated with a normal merge (`--no-edit`, no rebase): merge commit
  `407ca9c`. The only conflict was in `IMPLEMENTATION_REPORT.md`; it was
  resolved by keeping this report and appending the other delivery's own report
  verbatim as Part 2, so no editor content was lost. The merged tree was
  re-validated before the merge commit.
* Verified after the push: `git rev-parse HEAD` =
  `407ca9ce2cde26c7e4e95135a5c068ecd9ea4a60`; `git rev-parse origin/main` =
  `407ca9ce2cde26c7e4e95135a5c068ecd9ea4a60`; `git ls-remote origin
  refs/heads/main` = `407ca9ce2cde26c7e4e95135a5c068ecd9ea4a60`;
  `git merge-base --is-ancestor 407ca9c origin/main` exit 0 and
  `--is-ancestor adfdc64 origin/main` exit 0.
* Final `git status` on `main`: clean. Both stashes still listed (`stash@{0}`,
  `stash@{1}`) and neither was popped or dropped.
* Both existing stashes (`stash@{0}`, `stash@{1}`) and the unrelated untracked
  file `tests/test_runtime_session_terminal.py`, when present, were left
  untouched.

---

## 10. Not verified / remaining uncertainty

* No live Render, Telegram, Supabase, OpenRouter or web-endpoint call was made
  from this workspace, so the fixes were not observed in a running deployment.
* The new start/complete log lines were exercised by tests with captured logs,
  not in production.
* Whether the historical 458 requests came from the panel or the HTTP endpoint
  remains unknown, as does the root cause of the first 401.
* Whether `Task 34` was a deleted durable row or a provisional fallback row
  cannot be decided without database history; no SQL was executed.
* A valid credential still means a full catalog test is many requests; the fix
  bounds concurrency and stops after an auth failure, it does not make a valid
  full run cheap.
* The five pre-existing failures remain failing by design of this task's scope.

---

# Part 2 — preserved editor's report from origin/main

# IMPLEMENTATION REPORT — Taskloom Post-Send Message Behavior

## 1. Delivered behavior

A Taskloom **message** task now asks what should happen after the message is
sent. The choice is made with three inline buttons on the existing message
Details step, after the owner enters the message text:

| Button | Action chain |
| --- | --- |
| `Keep Message` | one `send_message` action; no wait, no delete |
| `Delete Instantly` | `send_message` → durable 2-second wait → `delete_message_by_id` |
| `Delete After Delay` | `send_message` → durable user-selected wait → `delete_message_by_id` |

The selected behavior is shown in the same wizard message:

- Details step: `After send: Keep Message`, `After send: Delete after 2 seconds`,
  or `After send: Delete after N minutes`.
- `Delete After Delay` adds one `Set delete delay…` input row. The owner sends a
  whole number of minutes (the existing custom-delay unit, 1–1440).
- Review and Edit-hub screens show the selected behavior.
- Choosing a different task action resets the behavior to `Keep Message`.

Exact button labels are preserved. No extra confirmation step was added.

## 2. Relationship to the live Task System

The upstream branch already contained the send-wait-delete execution contract
and its verified Render behavior. The owner reports Task 36:
sent once, persisted the relative boundary after send completion, resumed
without repeating the send, deleted the exact message, and finished with
`status=succeeded`, `attempt=1`.

This delivery does not replace that mechanism. It adds the three-choice
wizard UI on top of it and keeps the one execution path:

- `not_before_seconds` is the relative wait field.
- Bounded to 1–86400 seconds; mutually exclusive with an absolute `not_before`
  on the same action.
- Resolved only after the preceding action succeeds.
- Persisted as an absolute `wait_until` on the action run and as the
  occurrence's `retry_pending` + `retry_at` eligibility pair.
- A restart resumes the SAME recorded instant instead of starting a fresh wait.
- A wait consumes no attempt. A failed send does not start the wait or delete.

No competing relative-wait field was kept, and no second scheduler, executor,
Telegram client, update loop, database table, migration, or deletion mechanism
was added.

## 3. Exact message provenance

The wizard's delete action targets the message the send produced:

```json
{
  "name": "delete_message_by_id",
  "arguments": {
    "message_id": {"$ref": {"action": 1, "field": "message_id"}},
    "chat_id": {"$ref": {"action": 1, "field": "chat_id"}}
  },
  "not_before_seconds": 2
}
```

`SendMessageTool` records the returned `message_id` and `chat_id`, and declares
them as consumable output fields. It never invents an id when Telegram does not
return one; a later delete reference then fails instead of guessing.

`DeleteMessageByIdTool` accepts `chat_id` only as a provenance check. It must
equal the trusted chat of the run; a mismatch deletes nothing and cannot
redirect the deletion to another chat.

The custom-delay choice reuses the existing minute-based input and stores
`not_before_seconds = minutes × 60`. The fixed instant choice stores `2`.
Editing a stored chain detects both forms; a chain it cannot faithfully
reproduce is refused, never shortened.

## 4. Files changed in this delivery

- `backend/ai/task_wizard.py` — post-send choice constants, draft field,
  labels, two-action builder, review row, and exact edit round-trip detection.
- `backend/bot/handlers/taskloom.py` — three exact inline buttons, selected
  behavior feedback, delay input, reset on action change, and Edit-hub line.
- `backend/ai/tools/delete.py` — optional `chat_id` provenance check against the
  trusted run context.
- `tests/test_taskloom_post_send.py` — focused post-send tests.
- `tests/test_task_workflow_chain.py` — expected exact `chat_id` reference and
  the new `After send` review row.
- `IMPLEMENTATION_REPORT.md` — this report.

The merge commit also integrates 19 upstream commits that were already on
`origin/main` (workflow execution, relative waits, database restriction
handling, appearance/bandwidth work). Those changes are not re-described here
and were not modified except where the post-send UI needed to sit on the live
wait contract.

## 5. Tests and validation

Focused post-send suite:

```text
tests/test_taskloom_post_send.py
29 passed
```

All Task System and Taskloom suites:

```text
tests/test_task*.py tests/test_taskloom*.py
1109 passed, 1 failed
```

The single failure is pre-existing and was recorded by the upstream workflow
delivery:

```text
tests/test_task_scheduler.py::test_recovered_interrupted_occurrence_is_picked_up_by_run_once
Task 1 was not scheduled: interval advancement exceeded bound
```

It is unrelated to post-send behavior and was not changed.

Focused coverage includes:

- Keep creates exactly one `send_message` action.
- Instant creates `send_message` → 2-second durable wait → delete.
- Delay preserves the owner-selected minutes.
- The delete action references exactly action 1 `message_id` and `chat_id`.
- Each of the three button callbacks selects the right behavior.
- Invalid behavior, missing delay, zero/out-of-range delay, and contradictory
  absolute/relative waits fail safely.
- The occurrence parks after send, resumes with the same recorded instant, does
  not repeat the send, and deletes the exact recorded message.
- The real send tool records Telegram's returned identity and never invents one.
- The real delete tool refuses a different chat argument.

Static checks:

```text
python3 -m compileall -q backend        passed
git diff --check                        passed
```

## 6. Not verified from this workspace

- No deployment was triggered and no Render setting, environment variable, or
  deployment configuration was changed.
- The inline UI was not visually inspected in Telegram from this workspace.
- The merged code was not exercised on Render or against live Telegram.
- The separate pre-existing scheduler failure above remains unresolved.

## 7. Delivery

Feature merge commit:

```text
b1950a58980d09be133746eb48abbda40aed1968
```

This report is committed immediately after it on `main`. Remote HEAD, local
HEAD, ancestry, and the final working tree are verified after the push and
reported in the delivery message.
