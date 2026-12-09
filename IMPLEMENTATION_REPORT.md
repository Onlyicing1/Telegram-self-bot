# Implementation Report — Deterministic multi-step task execution (v1)

**Scope:** the first usable ordered workflow in Taskloom: send a Telegram message,
keep its exact message id, wait without blocking, delete that exact message, and
mark the workflow complete. Deterministic only — no LLM planning, no dynamic tool
selection, no conditionals or loops added by this delivery.

**Status:** implemented and verified OFFLINE. No Telegram, Supabase or provider
request was made from this workspace, and nothing was deployed. Every statement
about behaviour below is from source and from tests that use Telegram- and
DB-shaped doubles.

---

## 1. Existing implementation discovered

The mandatory inspection was done before any change. The Task System is far
more complete than a first version: the frozen two-table contract, ordered
action chains, durable waits, conditions and questions already exist.

| Capability | Where it lives | State before this delivery |
|---|---|---|
| Two durable concepts only (`ai_tasks`, `ai_task_occurrences`) | `supabase/migrations/20260829000001_create_ai_tasks.sql`, `backend/ai/database/task_repository.py` | Present |
| Ordered actions in `ai_tasks.actions`, immutable per-occurrence snapshot in `ai_task_occurrences.action_snapshot` | task repository, scheduler | Present |
| Sequential execution through the ONE `ToolExecutor` | `backend/ai/task_execution.py` (`TaskExecutionCoordinator`) | Present |
| References to an earlier action's declared output (`{"$ref": ...}`) | `backend/ai/task_contract.py`, `backend/ai/tools/base.py` | Present (used for `save_code`, `answer`, web search) |
| Durable ABSOLUTE wait (`not_before`) parking the occurrence on `retry_pending` + `retry_at` | `task_contract.resolve_action_waits`, `task_execution._park_at_wait` | Present |
| Per-action run records in bounded `result_metadata` / `error_metadata` | `task_contract.build_action_run`, `_persist_runs` | Present |
| Resume at the action that did not succeed | `_execute_chain` skip rule | Present |
| Occurrence uniqueness, owner scoping, CAS transitions, 3 attempts | repository, scheduler | Present |
| Single scheduler + `RuntimeSupervisor` lifecycle | `backend/ai/task_scheduler.py`, `backend/runtime/supervisor.py` | Present, untouched |
| Deterministic creation UI (Taskloom wizard) | `backend/ai/task_wizard.py`, `backend/bot/handlers/taskloom.py` | Present, single-action |
| Restart uncertainty | `task_scheduler.recover` → `restart_side_effect_uncertain` | Present |

**Conclusion:** rebuilding the chain engine would have duplicated working
architecture. The smallest correct implementation was to close three concrete
gaps the requested workflow exposed.

---

## 2. Root causes / what was actually missing

### 2.1 The send action did not expose the message it sent

`SendMessageTool.execute` called `telegram.send_message(...)` and **discarded the
returned serialized message**. Its result data was `{"text": ..., "chat_id": ...}`
and it declared no chainable output fields. `TelegramAPI.send_message` already
returns `serialize_message(msg)`, which contains the real `id` and `chat_id`.

Therefore a later `delete_message_by_id` action could not reference the sent
message. The requested workflow was impossible without searching chat history —
which the brief forbids and which this delivery did not add.

### 2.2 A relative “wait 2 minutes” was impossible for a recurring task

The only wait form was `not_before`: an absolute ISO instant that creation
resolves against “now” and stores in the task definition. For a daily task, that
instant is in the past on every run after the first, so the wait silently stops
waiting. The example workflow is inherently relative.

### 2.3 An ambiguous Telegram send could be retried

Three paths could repeat a non-idempotent side effect:

1. `SendMessageTool` caught `TelegramTimeoutError` and returned an ordinary
   failure. `classify_failure` treats every timeout as retryable, so the
   occurrence retried — up to three sends.
2. `_execute_chain` persisted an action as `running` before executing it. A
   retry over a `running` record executed the action again, including a send
   that may already have been delivered.
3. A lost per-action progress write (`_persist_runs`) was logged and ignored;
   the chain continued on an unrecorded external effect.

The occurrence-level `restart_side_effect_uncertain` contract covered only a
process restart while a row was `running`. It did not cover these in-process
retries.

---

## 3. Architectural decisions

1. **Exact identity, minimal data.** `SendMessageTool` records only
   `message_id` and `chat_id` and declares exactly those as
   `consumable_output_fields`. No Telethon `Message`, text, entities or media is
   persisted. A send whose id is unavailable succeeds but produces no
   `message_id`; a later reference then fails closed — it is never guessed.
2. **A relative wait resolved once.** Any action may carry
   `not_before_seconds` (1–86400) instead of `not_before`. Creation validates
   the bound. Execution resolves it to an absolute instant **once, at the
   moment the chain reaches that action** — after the preceding action
   returned — writes it on that action's run record as `wait_until`, and parks
   the occurrence on the existing `retry_pending` + `retry_at` pair. A restart
   reads the persisted
   instant and serves the remainder of the SAME wait. No new status, table,
   scheduler or blocking sleep.
3. **Explicit uncertainty at the action level.** A new run status,
   `uncertain`, means “the side effect may have happened; the result is not
   durable”. It is never a success and never a safe retry. A tool declares
   `non_idempotent = True` (send, ask-owner). The occurrence then fails as
   `action_side_effect_uncertain` with no retry:
   - Telegram timeout inside the tool (the tool returns `uncertain: true`);
   - the executor's own deadline cancelling a non-idempotent tool (`error=timeout`);
   - a `running` non-idempotent action found at the start of a retry;
   - a `succeeded` non-idempotent action whose progress write was lost.

   This is action-level metadata and a failure reason only: the occurrence
   status stays the existing `failed`, and no value is added to the database
   occurrence-status set.
4. **Proven failures keep the existing path.** A Telegram API refusal that
   proves nothing was sent (e.g. a validation/flood error raised before
   delivery) stays an ordinary terminal failure. The ordinary retry contract is
   unchanged for idempotent actions; a test proves a transient READ_ONLY action
   still reaches `retry_pending`.
5. **One closed creation workflow, no new surface.** The existing Taskloom
   wizard gains one field: “Delete after N minutes” for a static message task.
   It builds exactly two registered actions:
   `send_message` then `delete_message_by_id` with
   `{"$ref": {"action": 1, "field": "message_id"}}` and
   `not_before_seconds`. No arbitrary tool names, no free-form action payload,
   no natural-language parsing, no AI planning.
6. **No competing authority.** The scheduler, `RuntimeSupervisor`, claim CAS,
   `ToolExecutor`, notifications and recovery are untouched. All actions
   continue to run through `ToolExecutor.execute_calls`; `task_execution.py`
   never calls `tool.execute()`.
7. **The delete targets exactly one id.** `delete_message_by_id` receives the
   resolved integer, fetches that one message, verifies it is outgoing, and
   deletes only that id. It never searches history and never expands to a range.
   The chat is the trusted task destination injected by the coordinator — the
   same chat the send used.

---

## 4. Files changed

| File | Change | Why |
|---|---|---|
| `backend/ai/tools/message.py` | Returns `{"message_id", "chat_id"}`; declares `consumable_output_fields`; `non_idempotent = True`; a timeout is reported as `uncertain: true`; a missing id is never invented | The core hand-off and duplicate-send guard |
| `backend/ai/tools/question.py` | `non_idempotent = True` | A retried question is a second Telegram message |
| `backend/ai/tools/base.py` | Documents the optional `non_idempotent` property and adds `declared_non_idempotent()` | One shared declaration read by creation/execution |
| `backend/ai/task_contract.py` | Adds `not_before_seconds` (+ `resolve_relative_waits`, 1–86400 bound, mutual exclusion with `not_before`); adds the `uncertain` run status; adds the bounded `wait_until` field on a run record | Durable relative wait and explicit uncertainty, no schema change |
| `backend/ai/task_execution.py` | Resolves and persists a relative boundary once, taken from the clock when the waiting action is reached (after the preceding action returned); refuses to replay a `running`/`uncertain` non-idempotent action; stops on a lost progress write for such an action; reports `action_side_effect_uncertain` on timeout/exception | Closes the three duplicate-send paths and gives the wait its full duration |
| `backend/ai/task_candidate.py` | Preserves `not_before_seconds` at the untrusted-candidate boundary and bounds it | The wizard/AI candidate must not silently drop a wait |
| `backend/ai/task_creation.py` | Accepts the relative wait through the same creation validator | Creation re-proves the same contract as execution |
| `backend/ai/task_wizard.py` | `delete_after_minutes` draft field; builds the closed two-action workflow; review row; edit-mode round-trip/refusal | User-facing deterministic creation |
| `backend/bot/handlers/taskloom.py` | “Delete after…” input, prompt, display and clear row | Same, in the existing Glass wizard |
| `AGENTS.md` | §9 records the relative wait and the uncertain-side-effect rule | The source-of-truth document must not drift from the code |
| `tests/test_task_workflow_chain.py` | **New, 20 tests** | The focused contract below |
| `tests/test_task_send_execution.py` | Replaced the test that expected a timed-out send to retry, with the uncertain contract + a proven-failure test | The old expectation encoded the duplicate-message bug |
| `tests/test_task_trigger_events.py` | Replaced the send-timeout retry test with the uncertain contract; added an idempotent-action retry test | Preserve the retry assertion without retrying a send |

No other working-tree change was made. `backend/ai/task_scheduler.py`,
`backend/runtime/supervisor.py`, the repository and every migration are
untouched.

---

## 5. Implemented workflow capabilities

The example now exists as a durable, recurring-safe workflow:

```
action 1  send_message            {text}
          → result {message_id: 501, chat_id: -100…} recorded as SUCCEEDED
action 2  delete_message_by_id     {message_id: {"$ref": {"action": 1,
                                                           "field": "message_id"}}}
          not_before_seconds: 120
          → chain parks (retry_pending + retry_at) with wait_until persisted
          → wake at/after retry_at: delete exactly message 501
          → occurrence SUCCEEDED
```

- Actions run strictly in declared order; a failure stops the chain.
- References are validated at creation and re-proved before execution against
  the target tool's declared fields; self/future/missing targets fail closed.
- Progress is written after every completed action of a multi-action chain.
- A restart resumes at the first action that is not durably `succeeded`; the
  parked wait is excluded from recovery and keeps its original instant.
- A relative wait starts when the chain reaches the waiting action, after the
  preceding action completed: a 45 s send followed by 120 s parks at 165 s,
  never at 120 s.
- Bounds unchanged: at most 5 actions, 32 KiB action payload, 3 output fields
  with 128-char text, 6 KiB run record, 1–86400 s relative wait, 3 attempts.
- Owner isolation, occurrence-key uniqueness, versioning and CAS are unchanged.

---

## 6. Tests and exact results

New `tests/test_task_workflow_chain.py` — **20 passed**, covering:

1. send records only `message_id` + `chat_id` (no Telethon object/text);
2. send without an id invents nothing;
3. send → wait → delete uses the EXACT id, and the send runs once;
4. a restart serves the remainder of the SAME wait (early wake re-parks at the
   original instant, late wake deletes);
5. a completed action is not replayed on a retry;
6. an unregistered action, a forward reference and an undeclared field are
   rejected at creation;
7. action-count, wait-range, dual-wait and payload bounds;
8. owner isolation and occurrence uniqueness;
9. a lost result write for a send stops the chain and never resends;
10. a send timeout is `uncertain`, terminal, attempt 1, unclaimable;
11. an interrupted `running` non-idempotent action is not replayed;
12. `task_execution.py` contains no direct `tool.execute(...)` call;
13. the wizard builds the exact two-action workflow, survives the untrusted
    candidate boundary, and round-trips through edit prefill;
14. editing an unrepresentable chain is refused, never shortened;
15. out-of-range delete delays are refused;
16. a relative wait starts after the send completes (45 s send + 120 s wait
    parks at NOW+165, not NOW+120);
17. three early wakes spend no attempt, keep one boundary, and never re-send;
18. the scheduler leaves an early relative wait untouched and finishes the
    workflow on attempt 1 at the due wake;
19. uncertainty keeps the frozen occurrence contract: status `failed`, no
    `uncertain` occurrence status, uncertainty only in action metadata.

Existing suites:

| Check | Result |
|---|---|
| 17 task suites (chains, waits, delete, answers, questions, conditions, recovery, repository, scheduler, creation, candidate, wizard, Taskloom UI/editor/input, reliability, execution) | **521 passed, 1 failed** — the pre-existing `test_recovered_interrupted_occurrence_is_picked_up_by_run_once` |
| `tests/test_task_trigger_events.py` + `test_task_send_execution.py` + the new file | **67 passed** |
| Full suite | **8,295 passed, 27 skipped, 6 failed** in 190.09 s |
| `python -m compileall -q backend` | exit 0 |
| `git diff --check` | clean (exit 0) |

The six full-suite failures are the same six the repository already had before
this task, all unrelated (migration-count documentation, a hard-coded month, a
monotonic-clock assumption, a private-message count, and the same scheduler
recovery test above).

---

## 7. Database changes

**None.** No migration, no schema change, no SQL to apply. The wait uses the
existing `retry_pending` + `retry_at` pair; progress and uncertainty use the
existing bounded `result_metadata` / `error_metadata`; `ai_tasks.actions` and
`action_snapshot` keep the ordered definitions. `DATABASE_ARCHITECTURE.md` is
unchanged.

---

## 8. Recovery and remaining limits

- A crash after the send and before ANY progress write leaves the occurrence
  `running`. Recovery marks it `restart_side_effect_uncertain` and never
  resumes it: the delete does not happen. This is the existing honest choice —
  resuming would risk a second send.
- A Telegram timeout, an executor deadline, or a lost progress write always
  stops the workflow as `action_side_effect_uncertain`. If the terminal write
  itself cannot reach the database, the row stays `running` and the same
  restart contract resolves it later. In neither case is the send repeated.
- The relative wait is measured from the wall-clock instant the chain reaches
  the waiting action, after the preceding action returned. A slow send delays
  the delete by its own duration; it never shortens the wait. The instant is
  taken once and persisted, so a restart keeps it. The clock is per process;
  a process clock jump between the send and the wait shifts the boundary.
- A proven-but-ambiguous transport error that is NOT reported as a timeout
  (for example a raw connection reset inside the tool) remains an ordinary
  terminal failure: it cannot duplicate the message, but the workflow does not
  retry it either.
- The wizard expresses exactly one closed workflow (static message → delayed
  delete). Arbitrary multi-action chains still use the existing candidate/AI
  creation path, which was not changed.
- No new scheduler, executor, loop or Telegram update path was added. The
  single `RuntimeSupervisor` lifecycle and the single `TaskScheduler` remain
  the only authorities.

---

## 9. What was NOT live-tested

- No real Telegram send/delete was performed. The exact-id round-trip is proven
  against the `TelegramAPI` contract (`serialize_message` returns `id`) with a
  Telethon-shaped double; the real network path was not exercised.
- No Supabase call, no restart of a deployed process, no Render deployment.
- No live cron/wake was observed firing a parked wait. The scheduler claim and
  the `retry_at` eligibility are source-verified and covered by unit tests.
- Live verification of the wizard panel in Telegram was not possible here; the
  panel rendering and input handler are covered by the existing Taskloom tests
  plus the new builder tests, but the real button flow was not clicked.

---

# Prior deliveries (preserved verbatim)

# Implementation Report — Remaining bandwidth attribution and suppressed-work cleanup

**Scope of this report:** the investigation requested after `7f8aa65` was deployed
(2026-12-03) and the rate had already fallen from ~25.4 MB/h to ~2.23 MB/h
(≈55.7 MB / 24 h). It records what the source proves about the remaining
traffic, what was changed, and what remains unknown. It does not claim the
remaining bandwidth is explained or fixed.

Previous deliveries are preserved verbatim below this report.

---

## 1. What the production observation actually shows

| Observation | What it means | Evidence |
|---|---|---|
| Bandwidth fell ~25.4 → 2.23 MB/h after `7f8aa65` | The removed Supabase storm was the dominant source; ~2.23 MB/h remains | Owner's Render metrics |
| AI activity zero in the inspected samples | No AI provider traffic was involved in the remainder | Owner sample |
| Telegram connected, updates frequent | The MTProto session is live and is a legitimate traffic source | Owner sample |
| Supabase still refuses with `exceed_egress_quota` | The project is still restricted; the breaker keeps suppressing | Owner sample |
| **78 `AED_DB` lines in 3 minutes**, all saying the request was *suppressed* | These are **not 78 HTTP requests**. Every one of them is work that never reached a socket | Code, §2 |

The last row is the single most misread datum in this incident. The message text
("the request was suppressed and the existing degraded path was used") is emitted
by `SupabaseRestricted`, which `run_sync_db` raises **before** dispatching into
the worker pool (`backend/db/client.py`, `restriction.raise_if_restricted()` at
the top of `run_sync_db`) and which `HTTP1Session.send` raises again before the
socket. A suppressed line is therefore proof of **zero outbound bytes**, and
counting those lines as traffic overstates egress by the entire number.

## 2. Root causes of the repeated AED work

The Anti-Edit / Anti-Delete feature is **OFF** by default and was off in
production. It still produced the log volume because of two independent defects
on the "load the configuration, then check `enabled`" path.

### 2.1 The store probe was never cached while restricted

`backend/db/client.py::_aed_probe_store_sync()` returns `(mode, definitive)` and
`aed_store_mode()` cached the decision **only when `definitive` was true**. A
definitive result requires one of `42P01` / `PGRST205` / "does not exist" / "could
not find the table".

A provider restriction is none of those. The probe therefore raised
`SupabaseRestricted`, `aed_store_mode()` caught it, logged
`[AED_DB] store probe FAILED`, and returned `"legacy"` **without caching
anything** — so the next AED entry point probed again, and the one after that,
forever. Every AED surface paid this: `_read_config`, `_persist_state`,
`load_rows_async`, `_save_rows`, `cleanup_expired`, and the panel builders.

### 2.2 The configuration read retried every 5 seconds, forever

`backend/services/anti_edit_delete_service.py::ensure_loaded_async()` retries a
failed read no more often than `_LOAD_RETRY_SECONDS` (5.0). That is correct for a
transient outage and wrong for a confirmed restriction, which cannot succeed
until the plan changes.

The three capture handlers (`_aed_new_message`, `_aed_message_edited`,
`_aed_message_deleted`) each call `ensure_loaded_async()` **before** the
`is_enabled()` check, exactly as they must (an unloaded cache reads as
"disabled", which would silently drop captures in the startup window). So every
incoming update re-entered the retry path, and one attempt was made per 5-second
window:

```
3 minutes / 5 s      = 36 attempts
36 x 2 log lines     = 72   (probe FAILED + read FAILED)
+ a few from the panel / 6-hourly retention paths  = 78 observed
```

That arithmetic reproduces the production sample. The lines were real; the
requests were not.

### 2.3 The same 5-second retry existed in the private-message policy

`backend/services/private_message_service.py::ensure_loaded_async()` had an
identical `_LOAD_RETRY_SECONDS = 5.0` retry, reached from the incoming-message
gate for every eligible private message. It was not visible in the 3-minute
sample only because it requires inbound private traffic; the defect is the same.

## 3. Changes

| File | Why it changed |
|---|---|
| `backend/db/client.py` | Added `store_reads_blocked()` — one predicate over the existing breaker, so a caller can tell "transient failure, retry" from "provider refusal, retrying is pointless". `aed_store_mode()` now short-circuits to `"legacy"` while restricted: the same decision a failing probe produced, with no store call and no log line. The short-circuit is deliberately **not cached**, so the real probe runs again the moment the window closes. |
| `backend/services/anti_edit_delete_service.py` | `ensure_loaded_async()` skips the read attempt entirely while `store_reads_blocked()`. The feature stays fail-closed exactly as before (`_loaded` False => `is_enabled()` False => `default_state()`), and loads on the first event after recovery. The 5-second retry for genuine transient failures is unchanged. |
| `backend/services/private_message_service.py` | The same guard in its `ensure_loaded_async()`, for the same reason. Mutations remain refused until the stored state is actually known. |
| `tests/test_restricted_store_retry.py` | **New**, 9 focused tests (S6). Drives the real store helpers, the real service load paths and the real breaker. |
| `IMPLEMENTATION_REPORT.md` | This report. |

**Not changed, deliberately:** no new scheduler, executor, task, polling loop or
execution authority; no schema, SQL, migration or `DATABASE_ARCHITECTURE.md`
change; no Deep Save change; no change to the breaker, its boundaries, its
window schedule or its probe policy; no change to any feature's enabled
behaviour. The existing single Telegram update loop, `RuntimeSupervisor`
ownership and the 6-hourly `memory_cleanup` worker are untouched.

## 4. What the source proves about the remaining real traffic

Request counts below are derived from constants in the code. **Payload sizes are
not measured**, so no byte total is asserted.

| Path | Real outbound requests | Cost | Reducible without behaviour change? |
|---|---|---|---|
| Supabase (PostgREST) | **<= 96 / day** — the breaker admits exactly one recovery probe per window; windows double 60->120->240->480->900 s and cap at 900 s, so <= 4/hour at steady state | One refusal body per probe | No — this is the guard's own recovery mechanism |
| Render metrics API (`/v1/metrics/bandwidth`) | **288 / day** — `RENDER_CACHE_TTL_SECONDS = 300`, refreshed from the existing 30 s heartbeat but cached | Up to 30 days of hourly points per call | No — the 300 s maximum cache age is a documented governor safety property, and the read gates media admission |
| Telegram keepalive (`get_me`) | **1,440 / day** — `_INTERVAL = 60.0` | One small RPC | No — it is how a healthy-idle account proves liveness |
| Telegram session (updates/acks/reconnects) | driven by the account | — | No — this is the feature |
| Heartbeat, failsafe, memory cleanup | local; 4 DB-touching sweeps/day | — | Already minimal |
| Task scheduler wakes | <= 1,440 / day, silent on a restriction (only per-task scheduling failures log) | one suppressed-or-real query | No — it is the single scheduler |

**The honest conclusion is that this change does not reduce the ~2.23 MB/h by a
measurable amount.** Every attempt it removes was already suppressed before a
socket was opened, so the byte saving is zero or near it. What it removes is
recurring *work*: two suppressed store calls and two log lines every 5 seconds —
roughly **34,500 log lines/day** and **34,500 suppressed calls/day** that no
longer happen. Neither call ever reached a worker thread either: the breaker
raises at the top of `run_sync_db`, before `run_in_executor`.

### Why the remainder cannot be attributed from source

Attribution needs a measurement, not a reading of the code. The repository
already has the correct instrument and it is **off by default**:
`RENDER_EGRESS_ATTRIBUTION=1` (`backend/observability/egress_attribution.py`)
counts Telegram MTProto payload at the connection codec, HTTP request/response
bodies, and Telegram update constructor types, and emits a bounded summary from
the existing heartbeat. It is the only way to split the residual between
Telegram, the Render metrics read and HTTP responses. Nothing in this change
turns it on.

## 5. Disabled features: verified, not assumed

| Feature | Claim | Verification |
|---|---|---|
| Anti-Edit / Anti-Delete (default OFF) | No capture, no entity resolution, no store retry | Handlers return at `is_enabled()` before `_resolve_peer_identity`; the config read is now skipped entirely while the store is refused |
| Private-message policy | No entity resolution for out-of-scope events | `_scope_facts` + `identity_rejection` run as a zero-I/O prefilter before `ensure_loaded_async()` |
| Bio / Username engines | No polling when inactive | `_resume_bio_cron` / `_resume_username_cron` start the shared scheduler only when the stored state is active or the env flag is set |
| AED retention | Runs on the **existing** 6-hourly worker, not a new loop | `memory_cleanup` -> `cleanup_expired()`; it reads once per owner per sweep, which retention requires |
| Per-update attribution | No-op when disabled | `record_telegram_update` / `record_telegram_message` return immediately unless `RENDER_EGRESS_ATTRIBUTION=1` |

## 6. Tests

New file `tests/test_restricted_store_retry.py` — **9 passed**:

1. `store_reads_blocked()` follows the breaker (false -> true -> false).
2. `aed_store_mode()` dispatches **no** probe while restricted and logs nothing.
3. A cached definitive decision is still used and never re-probed.
4. The short-circuit is not cached: after recovery the real probe runs once and caches.
5. The production 3-minute window (36 x 5 s ticks) through the **real** load path emits **zero** `[AED_DB]` lines, leaves the feature disabled and leaves `state() == default_state()`.
6. The feature loads on the first event after recovery (guard never pins it).
7. A genuine transient failure keeps its bounded 5-second retry, and the read is retried once the window elapses.
8. The private-message config load is skipped while restricted.
9. The private-message config load runs after recovery.

Results actually observed:

| Command | Result |
|---|---|
| `pytest tests/test_restricted_store_retry.py -q` | **9 passed**, 0 failed |
| `pytest tests/test_supabase_quota_restriction.py tests/test_anti_edit_delete.py tests/test_private_message_management.py tests/test_private_message_scope.py tests/test_private_message_panel.py tests/test_private_message_db_security.py -q` | **389 passed, 1 failed** — the failure is the pre-existing `test_the_documented_counts_match_the_repository` (44 migration files vs the documented 43; this change adds no migration) |
| `pytest -q` (full suite) | **8,273 passed, 27 skipped, 6 failed** in 177.99 s |
| `python -m compileall -q backend` | exit 0 |

The 6 full-suite failures are exactly the known pre-existing set:
`test_database_architecture_doc::test_every_migration_file_is_classified_in_the_audit_section`,
`test_database_setup_order::test_the_audited_order_is_recorded_in_the_audit_table`,
`test_outbound_bandwidth_policy::test_utc_month_rollover_ignores_the_previous_month_floor`,
`test_private_message_db_security::test_the_documented_counts_match_the_repository`,
`test_render_bandwidth_sources_diagnostic::test_maybe_run_is_bounded_to_six_hours`,
`test_task_scheduler::test_recovered_interrupted_occurrence_is_picked_up_by_run_once`.
No new failure was introduced. (A seventh failure recorded in the earlier
baseline, `test_40_usage_read_side::test_daily_usage_read`, is wall-clock
dependent — it fails only before 02:00 UTC — and passed in this run.)

**The `7f8aa65` guard still works:** `tests/test_supabase_quota_restriction.py`
passed in full, unchanged. The breaker's boundaries, one-probe-per-window rule,
straggler rule, escalation cap and `FALLBACK_REASON_RESTRICTED` classification are
untouched by this change; `aed_store_mode()` consults the breaker and never
modifies it.

**Recovery is not delayed by the guard.** The breaker admits its probe from the
first caller that crosses the deadline. The task scheduler wakes at least every
60 s (`WAKE_INTERVAL_SECONDS = 60.0`) and every one of its queries crosses
`run_sync_db`, so a probe is still offered within a bounded minute after a window
expires.

## 7. Limitations and remaining uncertainties

1. **The residual ~2.23 MB/h is not attributed.** I can bound the request counts
   of every code path (table in S4) but not their bytes, and Render's metric is
   the only authority on what the platform actually counted. It is equally
   possible that the platform counts traffic this code cannot see (health-check
   responses, platform-level connections, inbound counted in the same series).
2. **No byte-level before/after measurement was made.** There is no development
   deployment, no Supabase egress allowance and no Render traffic in this
   environment. Any claim that this change lowers the Render number would be
   invented; the change removes work and log volume, not measured bytes.
3. **`RENDER_EGRESS_ATTRIBUTION` was not enabled.** It remains off, as designed.
   Turning it on for one day is the next step that would attribute the remainder.
4. **`_aed_probe_store_sync` remains unable to distinguish "restricted" from
   "not definitive" in its own result.** The fix works at the `aed_store_mode()`
   boundary instead of changing the probe's contract; the probe's classification
   semantics are unchanged.
5. **The private-message guard is reasoned, not observed in production.** The
   sampled logs contained AED lines only; the private-message path is fixed
   because it is the same defect, and its tests are synthetic.
6. **No profiling of CPU or executor saturation was done.** The "34,500
   calls/day" figure is arithmetic from the retry interval, not a profile, and
   it never represented worker-thread occupancy because the breaker raises
   before the executor is used.
7. **Render's health-check cadence is not visible in this repository.** If it is
   aggressive, its responses are part of the residual and cannot be reduced from
   application code.

## 8. Delivery

| Item | Value |
|---|---|
| Files modified | `backend/db/client.py`, `backend/services/anti_edit_delete_service.py`, `backend/services/private_message_service.py`, `IMPLEMENTATION_REPORT.md`; new `tests/test_restricted_store_retry.py` |
| Commit | `28d9128b7aa90dd0ca301c71a7a6ef949aa2a648` — `perf(db): stop retrying suppressed store reads during a restriction` |
| Branch | `main` |
| `origin/main` | `28d9128b7aa90dd0ca301c71a7a6ef949aa2a648` at the moment the code commit was verified (`git fetch origin +refs/heads/main:refs/remotes/origin/main` -> `git rev-parse origin/main` -> `git merge-base --is-ancestor HEAD origin/main`, exit 0). Report-only commits that record this table sit after it on the same branch; the code commit is the one that matters. |
| Working tree | clean; `git diff origin/main HEAD` empty |

---

# Prior deliveries (preserved verbatim)

The delivery below was the latest one before this report; its "Latest delivery"
line describes that earlier state, not the current one.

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
| Focused set (new file + negative cache + fallback cooldown/classification + external-call efficiency + request optimizations + repository + scheduler) | **118 passed, 1 failed** — the known pre-existing `test_task_scheduler.py::test_recovered_interrupted_occurrence_is_picked_up_by_run_once` |
| All `tests/test_task*.py tests/test_todo*.py tests/test_taskloom*.py` | **1,166 passed, 1 failed** — the same known failure |
| Full suite | **8,263 passed, 27 skipped, 7 failed** |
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
