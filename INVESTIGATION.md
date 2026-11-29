# Outbound Request & Recurring-Task Cost — Combined Source Investigation

**Date:** 2026-11-29

**Repository:** LifeOS / Telegram Self-Bot (`Onlyicing1/Telegram-self-bot`)

**Branch:** `main`

**Commit investigated:** `2bbc3e316dc695869242f5b36db967d50d3c70e0` (`origin/main`)

**Scope:** READ-ONLY source investigation of (a) the request cost of the
per-message task path, (b) the scheduler's polling and per-execution database
cost, and (c) what can be established about the owner's ~4-minute recurring
game task.

No production access was used. No Supabase request, SQL statement, Telegram
RPC, task execution, private task-configuration read or live measurement was
performed. No production code, test, schema, task row or roadmap item was
touched.

**Evidence labels**

- **VERIFIED FACT** — established directly from the current source at
  `2bbc3e3`.
- **INFERENCE** — derived from verified facts, with the reasoning and
  assumptions stated.
- **UNKNOWN / NOT VERIFIED** — not established by the available code and not
  measurable from this workspace.

---

## 1. Scope and objective

Two objectives are investigated together because they share one budget:

1. **Reduce controllable outbound egress and unnecessary resource
   consumption** without losing capabilities or runtime stability.
2. **Establish the real cost of the owner's ~4-minute game task** — how often
   it queries the database, what one execution costs, and what is genuinely
   unknown about it.

The questions answered from source only:

1. What the scheduler does **every wake**, independent of any task.
2. What one recurring-task execution costs **in database requests**, in order.
3. What one **Telegram message** costs the task path (event trigger + answer
   correlation).
4. Which requests are structurally required and which are avoidable.
5. What the reported ~4-minute task is, and what about it remains unknown.
6. Which optimizations are safe, ranked, with their failure modes.

---

## 2. Evidence baseline and integration of the previous report

| Item | Value | Label |
|---|---|---|
| Local worktree branch | `main` | VERIFIED FACT |
| Local worktree HEAD at start of this revision | `092d2f7` (this chat's earlier delivery attempt) | VERIFIED FACT |
| `origin/main` | `2bbc3e316dc695869242f5b36db967d50d3c70e0` | VERIFIED FACT |
| Commits since `d6faa5e` | `bbc742c` (roadmap objective), `89d6d2b` (merge), `2bbc3e3` (event-path investigation) | VERIFIED FACT |
| Local uncommitted changes | pre-existing tracked edits + 1 untracked test, unrelated to this work | VERIFIED FACT |

**How this revision relates to the previous one.** `origin/main` advanced
while this investigation was being written: `2bbc3e3` already replaced
`INVESTIGATION.md` with a focused investigation of the **per-message event
path** and its optimization ranking. That work is accurate and directly
relevant to the egress objective, so it is **integrated and preserved** here
(§11, §14, §15 R1/R4/R9/R10) rather than overwritten. This document adds the
findings that were missing:

- the scheduler's **unconditional 60-second poll** and its exact query cost
  (§4);
- the **16-request per-execution** ledger for a recurring task (§7);
- the **missing occurrence index** and the **absence of retention** (§10,
  §12.4);
- the **two redundant reads** the outcome notifier performs on every execution
  (§7 #13-#14) and the redundant `get_task` in `advance_next_run` (#15);
- the **4-minute task** analysis itself (§13).

**Why the analysis is against `origin/main`:** the shared worktree carries
unrelated uncommitted edits (some overlapping files upstream also changed), and
fast-forwarding it would overwrite that work. Sources were read from an
isolated extraction of `origin/main`; every line reference is against
`2bbc3e3`.

`IMPLEMENTATION_REPORT.md` already carries the upstream "investigation only"
note and is **not modified** by this revision.

---

## 3. Verified scheduler architecture

**VERIFIED FACT — one task scheduler, one execution coordinator, one execution
authority.**

| Component | Construction | Started |
|---|---|---|
| `TaskExecutionCoordinator` | `backend/runtime/supervisor.py:525-534` | used by both paths |
| `TaskOutcomeNotifier` | `backend/runtime/supervisor.py:546-549` | — |
| `TaskScheduler` | `backend/runtime/supervisor.py:550-552` | `await self._task_scheduler.start()` at `:570` |
| `TaskEventDispatcher` | `backend/runtime/supervisor.py:559-563` | bound to `task_events` |
| `TaskAnswerResolver` | `backend/runtime/supervisor.py:567-569` | bound to `task_events` |

- `TaskScheduler.run()` (`backend/ai/task_scheduler.py:470-481`) is the **only
  caller of `run_once()`** in `backend/` (verified by repository-wide search).
- The event path (`backend/bot/handlers/task_events.py:58-99`) rides the
  existing `events.NewMessage()` handler — no second update loop — and hands
  matched occurrences to the **same** `TaskExecutionCoordinator`.
- `TaskExecutionCoordinator.execute()` (`backend/ai/task_execution.py:568`) is
  the only execution entry; every action goes through the single
  `ToolExecutor` (`task_execution.py:1256-1268`).

**VERIFIED FACT — no second periodic send/poll mechanism exists for tasks.**
A repository-wide scan of `await asyncio.sleep(...)` finds only: the task
scheduler, the shared profile minute-boundary scheduler
(`backend/profile/scheduler.py:155` — Bio/Username only), heartbeat, keepalive,
failsafe, memory cleanup, runtime diagnostics, helper panel timers, provider
retry backoff and startup retry. `backend/ai/proactive.py` contains no loop.
None of them sends a chat message except the task path (through a tool) and the
profile engines (which set `about`/`first_name`, not a message).

**VERIFIED FACT — the scheduler is started once per process and is not
monitored.** `_start_task_scheduler()` is called only from
`RuntimeSupervisor.start()` (`:204`, guarded by `if self._task_scheduler is
None` at `:509`); `_stop_task_scheduler()` only from `stop()` (`:1122`). The
heartbeat has no task-scheduler liveness check and there is no
`_restart_task_scheduler`. `run()` re-raises `CancelledError` and otherwise
lets an escaping exception end the loop.

**INFERENCE (bounded):** the per-item guards (`_one()` in
`_execute_claimed_batch` and `_run_due_sweeps`) plus the repository's
degrade-to-fallback wrappers make an escaping exception unlikely; but if one
occurred, the loop would stay dead until the process restarted, silently
stopping every recurring task. Whether this has ever happened is **UNKNOWN**
(no production logs supplied).

---

## 4. Scheduler polling cadence and query behavior

### 4.1 The wake ceiling is 60 seconds — not the task interval

**VERIFIED FACT — `WAKE_INTERVAL_SECONDS = 60.0`, `MIN_WAKE_SECONDS = 1.0`**
(`backend/ai/task_scheduler.py:23-25`). `_sleep_seconds()` (`:448-467`) reads
`next_run_hint()` and sleeps `max(1, min(60, hint - now))`. Therefore:

- A task due in 240 s makes the loop sleep **60 s**, not 240 s: the scheduler
  wakes **four times** per 4-minute cycle.
- With no active task, `next_run_hint()` returns `None` and the loop still
  sleeps 60 s. **The 60 s poll is unconditional** while the scheduler runs.
- A boundary closer than 60 s is served exactly, because the sleep is clamped
  down to it.

### 4.2 Queries issued on every wake

**VERIFIED FACT — three requests per idle wake, four at a wake that executes a
task.**

| Step | Call | Repository query | Request |
|---|---|---|---|
| 1 | `_run_due_retries` → `list_due_retry_occurrences` (`task_scheduler.py:307-312`) | `select * from ai_task_occurrences where owner_id=? and status='retry_pending' and retry_at<=? order by retry_at limit 10` (`task_repository.py:1409-1411`) | `GET` |
| 2 | `_run_due_sweeps` → `list_due_tasks` (`:401-435`) | `select * from ai_tasks where owner_id=? and status='active' and next_run_at<=? order by next_run_at,id limit 10` (`task_repository.py:1256-1258`) | `GET` |
| 2b | when a sweep advanced a task, the loop repeats and issues `list_due_tasks` again (finds nothing) | same | `GET` |
| 3 | `_sleep_seconds` → `next_run_hint` (`:448-467`) | `select next_run_at from ai_tasks where owner_id=? and status='active' order by next_run_at limit 1` (`task_repository.py:1260-1263`) | `GET` |

**VERIFIED FACT — none of these is cached, coalesced or single-flighted.**
`_sleep_seconds` calls the repository every iteration; a failure falls back to
60 s (`:456-462`). `next_run_hint` is explicitly advisory and never degrades
the store (`task_repository.py:1261`).

**VERIFIED FACT — the scheduler does *not* fetch all active tasks every
cycle.** `list_due_tasks` filters `status='active'` **and** `next_run_at <=
now` server-side, bounded to 10 rows; normally it returns zero rows and the
body is `[]`. The cost is the **request**, not the row transfer.

**VERIFIED FACT — the task is not included in any broad task-list query.**
`list_tasks` (`task_repository.py:1251`) — the unbounded `select *` per owner —
serves the Taskloom panels and AI tools, never the scheduler.

### 4.3 Scheduler-wide arithmetic (derived only from the constants above)

| Quantity | Derivation | Result |
|---|---|---|
| Wakes per 4-minute cycle | 240 s ÷ 60 s ceiling | 4 |
| Idle wakes per cycle | 4 − 1 execution wake | 3 |
| Requests per idle wake | §4.2 | 3 |
| Requests per execution wake | 3 + 1 extra sweep | 4 |
| **Polling requests per 4-minute cycle** | 3×3 + 4 | **13** |
| Wakes per day | 86 400 ÷ 60 | 1 440 |
| Cases per day | 86 400 ÷ 240 | 360 |

**VERIFIED FACT (arithmetic on source constants):**

- Scheduler polling alone: **4 680 requests/day** (≈ 140 400/month).
- With **zero tasks configured**: 1 440 × 3 = **4 320 requests/day**
  (≈ 129 600/month), because the loop and its three reads are unconditional.
- Task-attributable polling: 4 680 − 4 320 = **360 requests/day** (the second
  due sweep at each execution wake).

**INFERENCE — reconcile this with the previous report's framing.** The
previous report classified the scheduler baseline as "small, bounded and not
per-message" and listed it as a non-candidate. Both statements are true and
compatible: at the previously observed ~7.7-8.7 requests/second of per-message
traffic, ~4 680/day is under 1 %. But in **absolute** terms it is a fixed
4 320-request/day floor that exists even with nothing due, and for an owner
whose traffic is one 4-minute task it is **42 %** of that task's total. It is
correctly *not* the first optimization (§15), but it is not negligible and is
now quantified.

---

## 5. Task retrieval and due-task selection

**VERIFIED FACT — due selection is one filtered, ordered, bounded query per
sweep** (`task_repository.py:1256-1258`):

```sql
select * from ai_tasks
where owner_id = ? and status = 'active' and next_run_at <= ?
order by next_run_at, id
limit 10
```

- Index `idx_ai_tasks_status_next_run (status, next_run_at)`
  (`supabase/migrations/20260829000001_create_ai_tasks.sql:37-38`) covers the
  predicate: each poll is an index probe, not a table scan.
- `MAX_TASKS_PER_WAKE = 10` and `MAX_SWEEPS_PER_WAKE = 20`
  (`task_scheduler.py:14, 28`) bound one wake to 200 due tasks; the sweep
  repeats only while a task actually advanced.
- The hint query reads **one column of one row**; its cost is the round trip.

**VERIFIED FACT — due selection is idempotent by construction.**
`_process_due_task` derives the occurrence key from the *task's stored*
`next_run_at` via `catch_up_occurrence` and `occurrence_key(task.id,
scheduled)` (`task_scheduler.py:314-338`; `backend/ai/scheduling.py:159-163`,
`:36-39`). Re-running the same wake with the same clock produces the same key,
and `create_occurrence` probes before inserting, so a retried wake cannot
create a duplicate.

---

## 6. Claim and concurrency mechanisms

**VERIFIED FACT — every claim and transition is a compare-and-set on the row's
current `status`, implemented as `.eq("status", current.status)` in the
`UPDATE` predicate.**

| Mechanism | Implementation | Guard |
|---|---|---|
| Claim | `claim_occurrence` (`task_repository.py:1431-1444`) | `update ... set status='running' where task_id=? and occurrence_key=? and owner_id=? and status=<observed>`; no row returned ⇒ lost race ⇒ `None` |
| Transition | `transition_occurrence` (`:1446-1490`) | same CAS plus the legal-transition table |
| Schedule advance | `advance_next_run` → `update_task` (`:1300`, `:1284-1299`) | `.eq("version", expected_version)`; bumps `version` by 1 |
| Duplicate occurrence | `create_occurrence` (`:1343-1357`) | pre-insert `get_occurrence` **and** unique index `uq_ai_task_occurrences_task_key (task_id, occurrence_key)` |

**VERIFIED FACT — execution concurrency is bounded, not serialised:**
`MAX_CONCURRENT_EXECUTIONS = 4`, via a semaphore in
`_execute_claimed_batch` (`task_scheduler.py:290-304`) and `_run_due_sweeps`
(`:421-433`).

**VERIFIED FACT — there is no lock table, advisory lock or separate lease.**
The claim CAS is the only duplicate guard, re-checked by `_execute_claimed`
before the coordinator runs (`task_scheduler.py:238-262`). A claim that does
not return `status='running'` returns `False` without executing (`:252-257`).

**INFERENCE:** any optimization that keeps the CAS predicate and the status it
compares against preserves claim safety; anything that removes the status guard
or reorders the claim after the side effect weakens it.

---

## 7. Per-execution database operations

**VERIFIED FACT — one successful execution of a static, single-action
recurring task costs exactly 16 PostgREST requests: 10 `GET`, 5 `PATCH`, 1
`POST`.** Order is the real call order for a due task with one `send_message`
action and no `ai_instruction`.

| # | Operation | Source function | Request | Frequency | Required? | Optimization opportunity |
|---|---|---|---|---|---|---|
| 1 | Read the task | `create_occurrence` → `get_task` (`task_repository.py:1344`) | `GET ai_tasks` | per execution | Ownership/validity re-proof; the scheduler already holds the row | Redundant (see R8 note) |
| 2 | Idempotency probe | `create_occurrence` → `get_occurrence` (`:1346`) | `GET ai_task_occurrences` | per execution | **Yes** — distinguishes “already exists” from a unique violation | Could become an upsert (larger change) |
| 3 | Create occurrence | `create_occurrence` → `insert` (`:1356`) | `POST` | per execution | **Yes** — durable execution record | No |
| 4 | Claim read | `claim_occurrence` → `get_occurrence` (`:1432`) | `GET` | per execution | Supplies the observed status for the CAS | **Yes** — the caller already knows it (`claimed`) |
| 5 | Claim write | `claim_occurrence` → `update` (`:1436`) | `PATCH` | per execution | **Yes** — the duplicate guard | No |
| 6 | Coordinator task read | `_execute_occurrence` → `get_task` (`task_execution.py:670`) | `GET` | per execution | Resolves the trusted `notification_destination` | Redundant when the row was just read |
| 7 | Action “running” read | `_persist_runs` → `transition_occurrence` → `get_occurrence` (`task_execution.py:1254`, `:1550`; `task_repository.py:1447`) | `GET` | **1 per action** | Supplies the CAS status | **Yes** — the status is known |
| 8 | Action “running” write | same → `_occurrence_transition_write` (`task_repository.py:1445`) | `PATCH` | **1 per action** | **Yes** — durable proof a side effect may have started | No — removing it weakens recovery |
| 9 | Action “succeeded” read | `_persist_runs` again (`task_execution.py:1283`) → `get_occurrence` | `GET` | **1 per action** | Supplies the CAS status | **Yes** |
| 10 | Action “succeeded” write | same → `update` | `PATCH` | **1 per action** | **Yes** — durable per-action result; prevents replay | No |
| 11 | Terminal read | `transition_occurrence("succeeded")` (`task_execution.py:952`) → `get_occurrence` | `GET` | per execution | Supplies the CAS status | **Yes** |
| 12 | Terminal write | same → `update` | `PATCH` | per execution | **Yes** — the outcome record | No |
| 13 | Notifier occurrence read | `TaskOutcomeNotifier.notify_persisted` (`task_notifications.py:29`) | `GET` | per execution | Only to confirm the status it was just told | **Yes** |
| 14 | Notifier task read | same (`task_notifications.py:32`) | `GET` | per execution | Only to read `notify_on_outcome` | **Yes** — the scheduler already holds the task |
| 15 | Advance read | `advance_next_run` → `update_task` → `get_task` (`task_repository.py:1285`) | `GET` | per execution | Supplies the merged row for `_validate_task_input` | **Yes** — only `next_run_at` changes |
| 16 | Advance write | `update_task` → `update` (`:1291`) | `PATCH` | per execution | **Yes** — advances `next_run_at`, bumps `version` | No |

**VERIFIED FACT — `_deliver_result` costs no database work by default:** it
returns before any Telegram call unless
`notification_destination.deliver_result is True`
(`task_execution.py:1843-1845`); `notify_on_outcome` is likewise only set when
the owner explicitly asked (`backend/ai/task_interpreter.py:651-655`;
`task_notifications.py:39`).

**INFERENCE — 7 of the 16 requests (44 %) are reads whose only purpose is to
re-obtain a row or status the caller already has** (#1, #4, #6, #7, #9, #11,
#13-#15). They are cheap per row but are full authenticated HTTP round trips,
paid on every execution of every task.

### 7.1 Request totals for the reported cadence

| Component | Per 4 min | Per day | Per 30 days |
|---|---:|---:|---:|
| Scheduler polling (§4.3) | 13 | 4 680 | 140 400 |
| Execution (#1-#16) | 16 | 5 760 | 172 800 |
| **Subtotal** | **29** | **10 440** | **313 200** |

**The task's own message also enters the per-message path.** `events.NewMessage()`
fires for the account's own outgoing message; `enforce_incoming` returns `True`
immediately for an outgoing event
(`backend/bot/handlers/private_message.py:455-456`); then
`TaskAnswerResolver.handle_event` queries before checking whether the message is
a reply (`backend/ai/task_answers.py:110-118`), and `TaskEventDispatcher.handle_event`
queries `list_event_tasks` (`backend/ai/task_event_dispatcher.py:143-163`;
`task_repository.py:1280-1282`).

**VERIFIED FACT:** each delivered task message therefore adds **2 more `GET`s**
(owner-authored ⇒ answer query + event query): **720/day** (≈ 21 600/month) for
360 messages.

**Total for one 4-minute static text task: 29 requests per cycle (= 10 440/day)
plus 2 per delivered message (= 720/day) ⇒ 11 160 requests/day ⇒ ≈ 334 800/month.**

---

## 8. Successful execution lifecycle (verified order)

```
TaskScheduler.run                                  task_scheduler.py:470
└─ run_once(reference)                             :442
   ├─ list_due_retry_occurrences                    :307   [GET]
   ├─ list_due_sweeps                               :401
   │  ├─ list_due_tasks                             :414   [GET]
   │  └─ _process_due_task                          :314
   │     ├─ parse_schedule + catch_up_occurrence      (pure CPU, no I/O)
   │     ├─ create_occurrence                       :344   [GET task, GET occurrence, POST]
   │     ├─ _execute_claimed                        :238
   │     │  ├─ claim_occurrence                     :249   [GET, PATCH  status→running]
   │     │  ├─ coordinator.execute                  task_execution.py:568
   │     │  │  ├─ get_task                          :670   [GET]
   │     │  │  ├─ re-prove chain contracts            (pure validation, fail-closed)
   │     │  │  ├─ _execute_chain                    :1003
   │     │  │  │  ├─ _persist_runs (mark running)   :1254  [GET, PATCH]
   │     │  │  │  ├─ ToolExecutor.execute_calls     :1256  → send_message → Telegram RPC
   │     │  │  │  └─ _persist_runs (mark succeeded) :1283  [GET, PATCH]
   │     │  │  ├─ transition_occurrence("succeeded"):952   [GET, PATCH]
   │     │  │  └─ _deliver_result                   :968   [no I/O unless opted in]
   │     │  └─ _notify_outcome → notify_persisted    :216   [GET, GET — then returns False]
   │     ├─ advance_next_run                        :382   [GET task, PATCH task]
   │     └─ _prepare_next_ahead                     :483   [0 for a static task]
   └─ next_run_hint (inside _sleep_seconds)         :448   [GET]
```

**VERIFIED FACT — the Telegram side effect is exactly one `send_message` RPC**
to the trusted destination. `backend/ai/tools/message.py` accepts only
`text`/`font`; the chat comes from `context.extra["chat_id"]`, injected from
`notification_destination` (`task_execution.py:670-681`).

**VERIFIED FACT — `_prepare_next_ahead` costs nothing for a static task:** it
returns before any I/O when `task.ai_instruction` is absent or blank
(`task_scheduler.py:497-499`).

**VERIFIED FACT — execution is silent by default.**
`_deliver_result` requires `deliver_result is True`
(`task_execution.py:1843`); `notify_persisted` requires `notify_on_outcome is
True` (`task_notifications.py:39`).

---

## 9. Failure and retry lifecycle

**VERIFIED FACT — the failure path adds a bounded number of requests and the
tool never retries the Telegram call internally.**
`SendMessageTool.execute` returns `ToolResult(success=False)` on a Telegram
exception (`backend/ai/tools/message.py:128-139`).

**VERIFIED FACT — classification and bounds:** only timeouts/temporary/rate
limit are retryable (`backend/ai/retry.py:24-43`); `MAX_ATTEMPTS = 3`, backoff
30 s then 60 s, capped at 15 min (`retry.py:7-9`, `:46-50`).

| Path | Additional DB work | Total for that execution |
|---|---|---|
| Action fails, permanent (ordinary Telegram error) | one `_persist_runs` (2) then `_fail` (2) | **≈14** (fewer than success: no second action write, no success transition) |
| Action times out (retryable, attempt < 3) | same action write, then `transition_occurrence("retry_pending")` (2) | **≈14** |
| Retry attempt (served by `_run_due_retries`, not `_process_due_task`) | claim (2) + coordinator (7) + notifier (2) | **≈11** + the retry-discovery `GET` |
| Retry exhausted (attempt 3) | claim (2) + coordinator (get_task 1 + one `_persist_runs` 2 + `_fail` 2) + notifier (2) | **≈9** |
| Stale claim (CAS loses) | one `GET` + one attempted `PATCH`, 0 executed | **2**, no side effect |
| Restart with `running` row | recovery `PATCH` only | **2** per row, at startup |

**VERIFIED FACT — a retry does not advance `next_run_at`.** Retries run through
`_run_due_retries` → `_execute_claimed_batch`, which never calls
`advance_next_run`; only `_process_due_task` does (`task_scheduler.py:382`).

**INFERENCE — the failure direction is bounded and not multiplicative:**

- A **permanently** failing boundary costs **14** requests — *less* than a
  successful one.
- A **retryable** failure costs 14, then ≈11 per retry; exhausted after 3
  attempts, ≈36 requests for that boundary versus 16 when it succeeds.
- Retries **never** create new boundaries, so the 4-minute cadence, the next
  occurrence and the schedule advance are unchanged.

**VERIFIED FACT — recovery does not duplicate side effects.** A `running` row
is resolved to `failed` with `restart_side_effect_uncertain`
(`task_scheduler.py:141-166`); only `claimed` (never started) rows are re-armed
(`:169-176`).

---

## 10. Recurring schedule advancement and storage growth

**VERIFIED FACT — the boundary is advanced from the *scheduled* instant, never
the finish time.** `catch_up_occurrence(schedule, task.next_run_at, reference)`
returns `advance_interval(scheduled, interval, now)`
(`backend/ai/scheduling.py:159-163`, `:146-153`), so a late wake cannot shift
the cadence forward.

**VERIFIED FACT — advancement happens after execution, with a version CAS, and
bumps `version`:** `advance_next_run(owner, task.id, task.version, following)`
(`task_scheduler.py:382-384`) → `update_task` → `.eq("version",
expected_version)` (`task_repository.py:1291`). A stale version returns `None`
and the sweep records `stale` (`task_scheduler.py:386-391`).

**VERIFIED FACT — the task row is not updated before sending.** The only
pre-send writes are the occurrence claim and the per-action “running” record.

**VERIFIED FACT — execution state is persisted separately:** one
`ai_task_occurrences` row per boundary, carrying `action_snapshot`,
`definition_version`, `scheduled_for`, and the bounded per-action run record in
`result_metadata`/`error_metadata` (both ≤ 8 KiB by CHECK;
`supabase/migrations/20260829000001_create_ai_tasks.sql:77-83`).

**VERIFIED FACT — there is no retention policy for terminal occurrences.**
`ai_task_occurrences` is deleted in exactly two places: a task deletion
(`task_repository.py:1330`) and an edit discarding future unstarted rows
(`:1272`). A 4-minute task therefore accrues **360 terminal rows/day ≈ 10 800
rows/month ≈ 131 000 rows/year** that are never reclaimed.

---

## 11. The per-message (event) task path — preserved and re-verified

This section carries forward the previous report's verified findings, checked
again against `2bbc3e3`.

### 11.1 Handler order on `NewMessage`

`backend/bot/handlers/task_events.py:58-99` registers one
`events.NewMessage()` handler (from `backend/bot/router.py:120`) and runs:

1. `private_message.enforce_incoming` (line 69) — private-message policy;
2. `TaskAnswerResolver.handle_event` (line 86), if configured;
3. `TaskEventDispatcher.handle_event` (line 97), if configured.

**VERIFIED FACT — the handler is silent:** a miss produces no Telegram message
and no user-visible result.

### 11.2 The private-message gate adds no steady-state PostgREST read

**VERIFIED FACT.** `enforce_incoming` has a zero-I/O prefilter: an outgoing
message returns immediately, and a non-private/contradictory event is rejected
before configuration is loaded (`backend/bot/handlers/private_message.py:453-468`).
For an eligible incoming private message it awaits
`private_message_service.ensure_loaded_async()` (line 468), a single-flight
cached load with a bounded 5-second retry after failure
(`backend/services/private_message_service.py:884-900`). Once loaded, the gate
contributes **0** PostgREST requests per message.

### 11.3 `TaskEventDispatcher`: one unconditional event-task read per message

**VERIFIED FACT — the query runs before any existence check.**
`handle_event` validates only a non-zero `chat_id` and a positive `message_id`,
then calls `list_event_tasks(self.owner_id, MAX_EVENT_TASKS_PER_MESSAGE)`
(`backend/ai/task_event_dispatcher.py:143-163`; `MAX_EVENT_TASKS_PER_MESSAGE =
20`). The query is `select * from ai_tasks where owner_id=? and status='active'
and schedule_type='event' order by id limit ?`
(`task_repository.py:1280-1282`). There is no cache, no “no event tasks”
short-circuit and no direction pre-filter.

**VERIFIED FACT — outgoing messages take the same path**, and `out` is part of
the trigger context, so event tasks may legitimately trigger on outgoing
messages (`backend/ai/task_trigger.py:260-265`).

**VERIFIED FACT — a matched event costs more, but matching is rare.** A match
calls `create_occurrence` (three requests) and claims through a read plus a CAS
update (`task_event_dispatcher.py:126, 210`;
`task_repository.py:1343-1376`, `:1431-1442`). Those are correctness-preserving
CAS paths, not the steady-state volume.

**VERIFIED FACT — the one-query-per-event behaviour is explicitly tested:**
`tests/test_external_call_efficiency.py:300-315` asserts
`repo.event_queries == 2` after two events with the comment “one authoritative
query per event, never more”. Any such change must preserve that invariant at
the repository boundary or update the test deliberately.

### 11.4 `TaskAnswerResolver`: the query precedes the reply check

**VERIFIED FACT.** `handle_event` validates `chat_id`, requires
`sender_id == self.owner_id` (`backend/ai/task_answers.py:105-113`), then
**immediately** executes `list_waiting_answer_occurrences(self.owner_id, 20)`
(`:115-118`; query at `task_repository.py:1419-1422`). `reply_to_message_id` is
read from the event but used only **after** the query, inside the correlation
proof.

**VERIFIED FACT — the correlation proof is exact and already fail-closed.**
`pending_question_correlation_error` requires a real integer
`reply_to_message_id` equal to the stored question's message id, the same chat
and the same owner (`backend/ai/task_contract.py:1282-1308`). A `None`,
boolean, non-integer or different target returns `answer_not_correlated`.

**VERIFIED FACT — that refusal is deliberately not logged.**
`handle_event` logs only correlation refusals other than
`answer_not_correlated` (`task_answers.py:126-133`), so skipping the query for
a message with no reply target changes neither the result nor the logs.

**VERIFIED FACT — consumption remains a single CAS.**
`resume_waiting_for_answer` moves only a still-parked row
(`waiting_answer → retry_pending`) and the scheduler resumes it
(`task_repository.py:1489-1519`); one message consumes at most one occurrence
(`MAX_RESUMES_PER_MESSAGE = 1`).

### 11.5 Anti-Edit / Anti-Delete

**VERIFIED FACT.** The feature is configuration-gated with a persisted,
cached per-owner document whose default is `enabled: False`
(`backend/services/anti_edit_delete_service.py`, `default_state()`). When
enabled it performs **3** requests per eligible private message in
dedicated-table mode (forced archive read + full-set upsert + prune delete) and
**9** in legacy shard mode. When disabled it performs **0**. Its production
state is **UNKNOWN**.

### 11.6 Steady-state request count per message

**VERIFIED FACT (configuration loaded; no event trigger matches; no parked
question; AED disabled):**

| Event | Private-message gate | Answer query | Event query | **PostgREST total** |
|---|---|---:|---:|---:|
| Incoming group / channel | 0 | 0 | 1 | **1** |
| Incoming private human | 0 | 0 | 1 | **1** |
| Outgoing (owner-authored), non-reply | 0 | 1 | 1 | **2** |
| Outgoing (owner-authored), reply | 0 | 1 | 1 | **2** |
| Any direction, AED enabled, eligible private human | 0 | as above | as above | **+3** (dedicated) / **+9** (legacy) |

A database failure in either task read is logged and degrades to the in-memory
fallback; it does not retry the HTTP request
(`task_repository.py:1179-1188`, `:1279-1283`, `:1419-1429`). There is no
per-message retry amplification and no request coalescing between two messages.

**INFERENCE.** With `M` messages per window and owner share `O`, the task path
costs `M + O·M` requests. At the previously observed 2 300-2 600 operations per
five minutes, `M` and `O` are **UNKNOWN**, so the observed total cannot be
apportioned; the shape is consistent with a per-message path of this size.

---

## 12. Resource and egress implications

### 12.1 Requests are not bytes

**VERIFIED FACT — the attribution counter measures request bodies only.** It
records `Content-Length` per request and excludes headers, TLS, TCP/IP and
MTProto framing; a bodyless `GET` is recorded as an exact zero-byte operation
(`backend/observability/egress_attribution.py:1-35`, `:234-238`, `:748-767`).
The Supabase client is pinned to HTTP/1.1 with `http2=False`
(`backend/db/transport.py:83`), so the API-key and bearer headers are **not**
HPACK-compressed across thousands of requests.

**INFERENCE (important):** a window of this traffic can show a near-zero
measured body total while still producing megabytes of NAT egress.
`unmeasured_operations = 0` is not evidence that all bytes were measured, and
the operation count must not be converted to bytes using body size.

### 12.2 Body sizes actually transferred (source-derived)

| Transfer | Body | Basis |
|---|---|---|
| Poll `list_due_tasks` (nothing due) | `[]` (≈2 B) | filtered server-side, 0 rows |
| Poll `list_due_retry_occurrences` (no retries) | `[]` | filtered on `status='retry_pending'` |
| Poll `next_run_hint` | 0-1 rows, one column | `select("next_run_at")` |
| Per-message answer query | up to 20 full occurrence rows **while a question is parked**, else `[]` | `select *`, `limit 20` |
| Per-message event query | up to 20 full task rows **when event tasks exist**, else `[]` | `select *`, `limit 20` |
| Execution: task row | ~0.6-1.5 KB | label + schedule + actions + destination + instruction (JSONB, CHECK-bounded at 16/32/4/16 KiB) |
| Execution: occurrence row | ~0.8-2.0 KB | key, action snapshot, timestamps, metadata ≤ 8 KiB |
| Write responses | the same row again | the repository requires the written row (`if not row: raise`), so each `PATCH` returns representation |

### 12.3 Estimate (INFERENCE — not a measurement)

Assumptions, stated so the estimate can be rejected rather than quoted as
fact: 300-800 bytes of non-body wire overhead per request (request line +
authenticated headers + TLS/TCP), ~1.2 KB average for a row-bearing body, and
the 11 160 requests/day derived in §7.1.

| Component | Requests/day | Body/day | Non-body/day | Per month |
|---|---:|---:|---:|---:|
| Scheduler polling | 4 680 | ≈0.01 MB | 1.4-3.7 MB | 42-112 MB |
| Execution (360) | 5 760 | 3.0-7.2 MB | 1.7-4.6 MB | 140-355 MB |
| Own-message event queries | 720 | ≈0.002 MB | 0.2-0.6 MB | 7-18 MB |
| **Total** | **11 160** | — | — | **≈190-485 MB/month** |

**INFERENCE:** one 4-minute static text task plausibly accounts for **roughly
0.2-0.5 GB of NAT egress per month**, i.e. **3-9 %** of the 5.56 GB month
reported in the earlier Render forensics. The dominant term is *per-request
overhead*, not payload.

**UNKNOWN / NOT VERIFIED:** real header size, the real deployment duty cycle,
whether the reported task is static or AI-assisted (§13), the production
message rate and owner share, the Anti-Edit enabled state, the deployed commit,
and the true PostgREST share of NAT. No production measurement exists for any
of them in this workspace.

### 12.4 Database-side (not egress) cost

**VERIFIED FACT — `ai_task_occurrences` has no index covering its
status-filtered queries.** Its indexes are
`uq_ai_task_occurrences_task_key (task_id, occurrence_key)`,
`idx_ai_task_occurrences_owner_scheduled (owner_id, scheduled_for DESC)` and
`idx_ai_task_occurrences_task_scheduled (task_id, scheduled_for DESC)`
(`supabase/migrations/20260829000001_create_ai_tasks.sql:86-91`). But:

- `list_due_retry_occurrences` filters `owner_id` + `status='retry_pending'` +
  `retry_at <= ? order by retry_at` — no index covers `status`/`retry_at`.
- `list_waiting_answer_occurrences` filters `owner_id` + `status='waiting_answer'`
  — same gap, and it runs on **every owner-authored message**.
- `list_recoverable_occurrences` filters `owner_id` + `status in (...)` — same
  gap, at every startup.

**INFERENCE:** each of these uses the owner index (or a sequential scan) and
filters in Postgres, so rows examined grow linearly with history — 10 800/month
for this one task, with no retention (§10). Egress is unaffected (the result is
normally empty), but CPU, buffer reads and latency grow without bound.
`get_occurrence` — the hot path inside every claim/transition — **is** covered
by the unique index, so per-execution reads stay cheap.

---

## 13. The reported 4-minute game task

### 13.1 What is verified about its shape

**VERIFIED FACT — the only persisted mechanism that sends a message on a
wall-clock cadence is a Taskloom task with `schedule_type='interval'`.**
`parse_schedule` supports `once|interval|daily|weekly|event`; only `interval`
carries a repetition period (`backend/ai/scheduling.py:24, 107`). A 4-minute
period is `schedule = {"seconds": 240}`.

**VERIFIED FACT — the canonical shape of “every N minutes say X” is a static,
single-action task.** The Taskloom contract test creates exactly this through
the production tool (`tests/test_task_candidate_contract.py:400-445`): the
persisted task is `schedule_type="interval"`,
`interval=timedelta(seconds=180)`,
`actions=[{"name":"send_message","arguments":{"text":"…"}}]`,
`status="active"`, `next_run_at` set; the scheduler produces exactly one
occurrence whose snapshot equals the task's actions, then advances
`next_run_at`. A 4-minute “game message” is this shape with `240` instead of
`180`.

**VERIFIED FACT — such a task is executed by the existing scheduler only.** It
is not AI-assisted unless the row carries an `ai_instruction`; with none,
`_execute_occurrence` skips preparation (`task_execution.py:734`, `:866`) and
`_prepare_next_ahead` returns immediately (`task_scheduler.py:497-499`). No
provider request is made for a static task.

**INFERENCE (high confidence):** the reported task is an interval task with one
`send_message` action and — if it simply sends a fixed game message — no
`ai_instruction`. Under that assumption §7 costs **16 DB requests and exactly
one Telegram send per 4 minutes**, i.e. 360 sends/day (≈10 800/month), and the
per-message path adds 2 `GET`s per send.

### 13.2 What remains UNKNOWN

| Question | Status |
|---|---|
| The task's actual id, label, interval value, destination chat | **UNKNOWN** — requires the private task row; inaccessible without the Supabase access this task forbids |
| Whether its text is static or generated (`ai_instruction` present) | **UNKNOWN** — changes the cost materially (§13.3) |
| Whether `notify_on_outcome` / `deliver_result` are true | **UNKNOWN** — if either is true, each execution adds a Telegram message (`deliver_result` re-sends the tool's own text, a visible duplicate in Saved Messages) |
| Whether it is currently failing and retrying | **UNKNOWN** — retries add ~11-25 requests per boundary while failing (§9) |
| Its measured request/NAT share | **UNKNOWN** — no production telemetry supplied |
| Whether production runs this commit | **UNKNOWN** — only the repository state is verified |

### 13.3 If the task is AI-assisted

(`ai_instruction` set): the same execution adds one preparation `get_task`
(`task_execution.py:1587`) at horizon time, an AI provider call (possibly
repeated up to the preparation attempt budget), a `transition_occurrence`
persistence of the prepared action (read + write), and at the boundary the same
16 requests minus provider work — plus, on the execute-time path, another
provider round.

**INFERENCE:** that case is dominated by provider latency and cost, not by the
DB requests, and the recommendation in §17 does not address it.

### 13.4 Duplicate paths: none

**VERIFIED FACT:** `run_once` has exactly one production caller; the event
dispatcher shares the same coordinator and repository; no second scheduler,
executor or Telegram loop exists (§3). The only apparent overlap is benign: the
same `send_message` tool is reachable from the interactive AI path and the
scheduler, through one registry and one executor.

---

## 14. Prior findings: retained and corrected

**Retained VERIFIED FACTS (still true at `2bbc3e3`):**

- PostgREST is pinned to HTTP/1.1, so repeated authentication headers are not
  HPACK-compressed (`backend/db/transport.py:83`).
- The attribution counter measures request **bodies** only; a bodyless `GET` is
  an exact zero-byte operation (`egress_attribution.py:1-35`, `:234-238`).
- Neither task read has a retry loop (`task_repository.py:1179-1188`).
- `/api/db/stats` is **not** a PostgREST N+1: session and message repositories
  are in-memory even with Supabase (`backend/ai/database/manager.py:64-68`).
- The reported Render source split was NAT ≈ 99.8 % / HTTP ≈ 0.2 %, and the
  source diagnostic does not zero-fill missing hours; that observation is
  carried forward unchanged.
- All `ai_tasks` writes in the backend go through one process-wide repository
  (`create_task`/`update_task`/`delete_task`), which is what makes in-process
  write-through invalidation exact (`manager.py:64-90`;
  `task_repository.py:1205, 1284, 1306`).

**Corrected — the older hard-limit verdict is obsolete.** The prior Render
report concluded there was no independent 100 %-of-effective hard cap. That is
no longer true: current `main` defines
`MONTHLY_HARD_LIMIT_BYTES = MONTHLY_TARGET_BYTES` (4 000 000 000)
(`backend/services/outbound_bandwidth_service.py:65`) and an independent
`_assert_monthly_hard_limit` (`:572-620`) that runs before the staged policy in
both the async and sync paths (`:934`, `:956`). The 4 GB stop exists for
governed non-text payloads. It still does **not** govern PostgREST reads,
Telegram RPCs or any traffic that never calls the governor; the request-volume
work here is therefore orthogonal and remains necessary.

**Corrected — the scheduler baseline is quantified, not merely “small”.** See
§4.3. It remains correctly ranked below the per-message and per-execution
wins, but it is a fixed 4 320-request/day floor (42 % of a single 4-minute
task's total), not an unmeasured constant.

**Still UNKNOWN:** production messages per minute, owner-authored fraction and
reply fraction; Anti-Edit enabled state and archive size; the deployed commit;
actual per-request header size and the true PostgREST share of NAT; whether two
service instances ever overlap during a deploy.

---

## 15. Ranked optimization candidates

Ranking criteria, in order: expected reduction in request count, safety and
correctness risk, implementation complexity, preservation of user-visible
functionality.

### R1 — Reply-target short-circuit in `TaskAnswerResolver`

- **Files/functions:** `backend/ai/task_answers.py:105-118`
  (`handle_event`).
- **Current verified behavior:** every owner-authored message with a valid
  `chat_id` runs `list_waiting_answer_occurrences` **before** checking
  `reply_to_message_id`; a non-reply pays a round trip for a guaranteed `False`
  (§11.4).
- **Change:** after the chat-id and owner checks, return `False` unless
  `reply_to_message_id` is a positive integer; only then query.
- **Reduction:** one `GET` per owner-authored **non-reply** message —
  `O·(1−R)·M` per window. For the 4-minute task's own sends: **360/day**. At
  scale this is the largest zero-state win.
- **Egress benefit:** proportional to the removed requests (INFERENCE).
- **Complexity:** minimal — one early return, no other line changes.
- **Risk:** **none identified.** The correlation proof already requires an
  exact integer reply match (`task_contract.py:1282-1308`); the
  `answer_not_correlated` refusal is deliberately unlogged
  (`task_answers.py:126-133`); nothing is mutated before `_consume`; a real
  answer is by contract a reply to the question message.
- **Invalidation/concurrency:** none — no cache is introduced.
- **Failure modes:** a message that could legitimately be an answer without a
  reply target would be missed — impossible under the existing contract.
- **Capability preserved:** fully; question/answer continuation is unchanged.

### R2 — Make the outcome notifier opt-in *before* its two reads

- **Files/functions:** `task_scheduler.py:216` (`_notify_outcome`), `:238`
  (`_execute_claimed`), `:314` (`_process_due_task`);
  `backend/ai/task_notifications.py:28-44`.
- **Current verified behavior:** every execution performs `get_occurrence` +
  `get_task` (`:29`, `:32`) and only then reads `notify_on_outcome` (`:39`),
  which is `False` unless the owner explicitly asked.
- **Change:** pass the already-read task (or its boolean) from
  `_process_due_task`; keep the existing reads for the retry path, which has no
  task row.
- **Reduction:** 2 per execution — **720/day (6.5 %)** for this task.
- **Complexity:** very low. **Risk:** very low — no durable state is written or
  validated; a wrong flag can only skip or delay a notification.
- **Invalidation:** none; the row comes from the `list_due_tasks` read that
  produced the execution.
- **Failure modes:** a stale row suppresses one notification (non-durable).
  Opted-in notifications are unaffected.

### R3 — Advance the schedule with one conditional `PATCH`

- **Files/functions:** `task_repository.py:1300` (`advance_next_run`), `:1284`
  (`update_task`), and the in-memory twin at `:656`.
- **Current verified behavior:** `advance_next_run` → `update_task`, which
  reads the whole task (`:1285`) only to merge and validate it before writing
  `next_run_at` and `version+1`.
- **Change:** a dedicated advance path that patches `next_run_at` with
  `.eq("version", expected)` and the same `version+1` bump.
- **Reduction:** 1 per execution — **360/day (3.2 %)**.
- **Complexity:** low. **Risk:** low-moderate: the version bump must be
  preserved (it is what invalidates a stale prepared action,
  `task_execution.py:1665-1671`) and the CAS must stay.
- **Failure modes:** skipping whole-row validation could persist an invalid
  `next_run_at` — bounded by the column constraints; every other field keeps
  using `update_task`.

### R4 — Negative event-task cache with write-through invalidation

- **Files/functions:** `SupabaseTaskRepository.list_event_tasks`
  (`task_repository.py:1280-1283`).
- **Current verified behavior:** one `GET` per message in both directions,
  including outgoing, whether or not an event task exists (§11.3).
- **Change:** remember per owner “no active event task as of this instant”
  with a short TTL; never cache task rows. Invalidate on `create_task`,
  `update_task`, `delete_task`, and on fallback transitions.
- **Reduction:** up to one `GET` per message while no active event task exists
  (`M` per window) — for this task's own sends, **360/day**; zero while event
  tasks exist; plus one query per mutation.
- **Complexity:** moderate (negative sentinel + 6-8 invalidation hooks; the
  codebase already has the pattern at `backend/bot/handlers/ai_unified.py:57-73`,
  `:259-292`).
- **Risk:** low-moderate. Negative-only means no task definition is ever served
  stale; the worst case is a TTL-bounded delay for a task created by another
  process.
- **Failure modes:** a future write path bypassing the three repository
  methods would not invalidate (mitigated by TTL and by placing the hook in the
  repository); serving the cache while degraded would hide fallback tasks
  (bypass the cache whenever fallback is active).

### R5 — Add the missing occurrence indexes

- **Files:** a new additive migration; classification in
  `DATABASE_ARCHITECTURE.md` per project rules.
- **Current verified behavior:** §12.4 — three status-filtered queries have no
  covering index while the table grows ~10 800 rows/month for this task.
- **Reduction:** 0 requests; removes linear growth in rows examined by the
  per-minute retry query, the per-owner-message waiting-answer query and the
  startup recovery query.
- **Complexity:** low (additive `CREATE INDEX`). **Risk:** low. Needs migration
  approval and the mandatory audit-doc update; no data or behavior change.

### R6 — Collapse read-before-CAS in `claim_occurrence` / `transition_occurrence`

- **Files/functions:** `task_repository.py:1431-1490`; call sites in
  `task_scheduler.py` (`:142`, `:171`, `:188`, `:203`, `:249`, `:369`) and
  `task_execution.py` (`:952`, `:1380`, `:1491`, `:1550`, `:1936`, `:1983`).
- **Current verified behavior:** each transition reads the row to learn its
  status, validates the legal-transition table, then writes with the status CAS.
- **Change:** require `expected_status` from callers (who already know it) and
  validate the transition table against that value, removing the pre-read.
- **Reduction:** one `GET` per transition — 4 on the success path
  (**1 440/day, 13 %**) and more on failure/retry paths.
- **Complexity:** moderate-high. **Risk:** moderate — this is the
  duplicate-execution guard. The CAS predicate and compared status must remain
  identical, and a wrong expectation must fail closed (0 rows ⇒ `None`), never
  execute.
- **Failure modes:** a mis-specified expectation turns a legitimate transition
  into an honest “stale”, never a duplicate side effect. Needs a dedicated
  regression suite over recovery, retry, question resume and wait parking.

### R7 — Replace the per-wake `next_run_hint` request with an in-memory boundary

- **Files/functions:** `task_scheduler.py:448-467`; invalidate on
  `advance_next_run`, task create/pause/resume/edit/delete
  (`backend/ai/task_management.py`), and reset in `recover()`.
- **Current verified behavior:** one `GET` every wake (1 440/day) purely to
  compute the sleep length; failures already fall back to 60 s.
- **Reduction:** **1 440/day (13 %)**.
- **Complexity:** moderate — one value plus invalidation points, no new
  component. **Risk:** moderate: the hint is advisory **by design**
  (`task_repository.py:1261`), so a stale value can only make a boundary up to
  60 s late — exactly today's documented fallback. Must be in-memory only and
  dropped at startup/recovery.
- **Failure modes:** a missed invalidation delays one boundary by ≤60 s; no
  duplicate, no loss.

### R8 — Remove the redundant task read in `create_occurrence`

- **Files/functions:** `task_repository.py:1343-1348`.
- **Current verified behavior:** `create_occurrence` re-reads the task
  (`get_task`) even though the scheduler/dispatcher already holds an
  owner-scoped active row moments earlier.
- **Reduction:** one `GET` per execution (or per matched event) — **360/day**
  here.
- **Complexity:** low, but it touches a correctness-sensitive CAS path.
  **Risk:** low-moderate (the ownership re-proof must be preserved by passing a
  validated task or its id+version).
- **Failure modes:** accepting an unvalidated task object could snapshot a
  stale action set — mitigate by passing only a re-proved id/version.

### R9 — Positive event-task snapshot cache

- **Reduction:** the same per-message `GET` as R4, but also when event tasks
  exist.
- **Risk:** high relative to R4 — the dispatcher uses the cached `version` and
  `actions` to build the occurrence snapshot
  (`task_event_dispatcher.py:205-217`), so a missed invalidation can execute an
  old action set, and a paused or deleted task can fire until the TTL expires.
- **Recommendation:** do not implement before R1/R4 are measured and the
  invalidation tests exist.

### R10 — Anti-Edit per-capture read elimination and conditional prune

- **Current verified behavior:** when enabled, 3 requests per eligible private
  message in dedicated mode, 9 in legacy (§11.5).
- **Change (without disabling):** use the archive cache `_save_rows` already
  maintains instead of `force=True`; skip the prune `DELETE` when the row set
  did not shrink; invalidate the service cache after the retention worker's
  direct sweep.
- **Reduction:** 3 → 1 per capture in the common no-prune case; legacy 9 → 2.
- **Risk:** moderate — the forced read currently protects against the retention
  worker deleting rows behind the cache; without the invalidation an expired
  row could be resurrected.
- **Conditional:** only worth doing if production shows the feature enabled
  (**UNKNOWN**).

### R11 — Retention for terminal occurrences

- **Files:** a bounded maintenance delete (`backend/observability/maintenance.py`
  is the natural home) or a repository method; no schema change.
- **Reduction:** table size, backup size and every owner-scoped scan; no
  request reduction.
- **Complexity:** moderate. **Risk:** moderate — must never delete a
  non-terminal row, must respect `task_id ON DELETE RESTRICT`, and must not
  break the Taskloom history panel. Requires an owner-approved retention window.

### R12 — Raise/replace the 60 s poll ceiling

- **Current verified behavior:** 4 320 idle requests/day with zero tasks due
  (§4.3).
- **Reduction:** up to 3 240/day (29 %) if the loop slept to the next boundary.
- **Complexity:** high — retry latency is currently covered by the same 60 s
  ceiling; honouring `retry_at` requires the hint to carry it, which adds a
  query or a cache. **Risk:** high (changes documented retry semantics). Not
  recommended now.

### Non-candidates (verified fine or explicitly rejected)

- **Waiting-answer cache or correlation index:** rejected. After R1 the only
  remaining owner-message queries are replies, and a cold/stale cache makes the
  resolver return `False` for a valid answer, leaving the question parked
  forever — precisely the failure this task forbids.
- **Disabling Anti-Edit / Anti-Delete:** rejected. It already costs nothing
  when disabled; when enabled, R10 addresses it without removing the capability.
- **Removing the pre-action “running” write or the terminal write:** rejected —
  it weakens durable recovery, idempotency and replay protection.
- **Skipping the claim CAS, or deriving the occurrence key from “now”**:
  rejected — duplicate execution.
- **Changing the 4-minute interval, pausing or disabling the task:** rejected.
  The task must continue sending every 4 minutes unless the owner approves
  otherwise.
- **A second scheduler, cache service, batched endpoint or Realtime
  subscription:** rejected — architecture the task forbids.

---

## 16. Risk analysis and capability preservation

| Capability | How it is protected | What would break it |
|---|---|---|
| Exactly-once per boundary | deterministic `occurrence_key` from the stored boundary + unique index + status CAS | deriving the key from “now”; removing the unique index |
| No duplicate side effect after restart | `running` → `failed(restart_side_effect_uncertain)`, never retried | retrying `running` rows |
| No replay of a succeeded action | per-action run record + `already_succeeded` skip | removing the `_persist_runs` writes |
| Retry bounds | `MAX_ATTEMPTS=3`, exponential backoff, `retry_at` eligibility | retrying immediately or beyond 3 |
| Owner ownership | `owner_id` in every query; re-proved in the coordinator | accepting a row without the owner check |
| Cadence stability | advance from the scheduled instant, not the finish time | advancing from `now` |
| Task edits | version CAS; prepared actions re-proved against the version | caching a task row without a version check |
| Question/answer continuation | exact reply correlation + single resume CAS | skipping the query when a reply target exists; caching parked rows |
| Notifications | only when opted in | treating “no notification” as a state change |

Every recommended candidate keeps the CAS predicates, the occurrence row, the
per-action records and the recovery contract. R1 introduces no state at all;
R2/R3 add none; R4 adds a negative-only sentinel with write-through
invalidation; R6 is the only one touching the guard itself and needs the
heaviest test burden.

---

## 17. Recommended first optimization

**Recommendation: R1 — the reply-target short-circuit in `TaskAnswerResolver`.**

Why this one first, on the required criteria (smallest, safest,
highest-value):

- **Smallest:** one early return in `handle_event`; no new state, no
  migration, no cache, no invalidation, no new component.
- **Safest:** provably behaviour-preserving. The correlation proof already
  requires an exact integer reply target, that refusal is unlogged, nothing is
  mutated before `_consume`, and a legitimate answer is a reply by contract.
  The skipped and queried cases have identical observable behaviour.
- **Highest value:** it removes one request from **every owner-authored
  non-reply message** — `O·(1−R)·M` per window. For the reported 4-minute task
  alone that is **360 requests/day**; for any chatty account it is the largest
  zero-risk reduction available, because the same query currently serves every
  outgoing message including the task's own sends.

Concrete scope for the follow-up implementation task:

1. In `TaskAnswerResolver.handle_event`, after the `chat_id` and owner checks,
   return `False` unless `reply_to_message_id` is an `int` (not `bool`) and
   `> 0`; only then call `list_waiting_answer_occurrences`.
2. Add a focused test with a counting fake: a non-reply performs **zero**
   repository calls; a reply performs exactly one.
3. Change nothing else — no cache, no repository change, no scheduler change.

**Immediate follow-ups for the recurring-task path (recommended in the same
implementation phase, after R1):** **R2** (notifier, 720/day) and **R3**
(advance, 360/day). Together R1-R3 remove **1 440 requests/day — about 13 % of
this task's 11 160/day — with no new state and no change to durability,
cadence, content or destination.** Then **R4** (at scale) and **R5** (the
additive index) as the first structural changes.

**Do not** start with R6, R7 or R12: higher impact, but each needs the safety
work and measurement described above.

---

## 18. Measurement plan (for the implementation that follows)

**What exists today:** `[RENDER_EGRESS]` summaries report, per category and
label, `operation_count`, `exact_payload_bytes`, `estimated_payload_bytes`,
`unmeasured_operations` and failures
(`backend/observability/egress_attribution.py:330-410`). PostgREST is recorded
under `supabase_rest` / `postgrest` (`backend/db/transport.py:78-84`); there is
**no per-call-site label**, so all request classes share one counter.

1. Record a baseline of `supabase_rest` operation count per five minutes plus
   the Telegram message count for the same window, for at least one quiet hour
   and one active hour.
2. Apply R1 only. Re-measure. The expected change is one operation fewer per
   owner-authored non-reply; if the message counts are unknown, the drop will
   be visible but unapportioned.
3. Apply R2/R3. Re-measure the scheduler-adjacent operations (they are a small,
   steady component and should drop by ~3 per execution).
4. Only then consider R4/R5, with a before/after comparison over a full day.
5. Treat body bytes as secondary: the counter cannot see headers, so the
   request count — not `exact_payload_bytes` — is the primary metric.

---

## 19. Evidence references

All references are against commit `2bbc3e316dc695869242f5b36db967d50d3c70e0`.

| Fact | Reference |
|---|---|
| Wake ceiling 60 s, floor 1 s | `backend/ai/task_scheduler.py:23-25` |
| Sleep computation, advisory hint fallback | `backend/ai/task_scheduler.py:448-467` |
| Loop, single `run_once` caller | `backend/ai/task_scheduler.py:470-481` |
| Retry discovery per wake | `task_scheduler.py:307-312`; `backend/ai/database/task_repository.py:1409-1411` |
| Due sweep and second sweep | `task_scheduler.py:401-435`; `task_repository.py:1256-1258` |
| Hint query (one column, one row) | `task_scheduler.py:448-467`; `task_repository.py:1260-1265` |
| Due-task creation, execution, advance order | `task_scheduler.py:314-399` |
| Claim CAS | `task_scheduler.py:238-262`; `task_repository.py:1431-1444` |
| Transition CAS + legal transitions | `task_repository.py:1446-1490` |
| Task advance CAS + version bump | `task_repository.py:1284-1300` |
| Occurrence idempotency probe + insert | `task_repository.py:1343-1357` |
| Coordinator entry and validation | `backend/ai/task_execution.py:568-620` |
| Trusted destination task read | `task_execution.py:670-681` |
| Per-action durable writes | `task_execution.py:1254, 1283, 1538-1568` |
| Terminal success write | `task_execution.py:952-967` |
| Result delivery opt-in | `task_execution.py:1825-1845` |
| Failure classification / retry bounds | `task_execution.py:1891-1991`; `backend/ai/retry.py:7-50` |
| Notifier reads before the flag check | `backend/ai/task_notifications.py:28-44` |
| Prepare-ahead skipped for static tasks | `task_scheduler.py:497-499`; `task_execution.py:1570-1600` |
| Handler order on `NewMessage` | `backend/bot/handlers/task_events.py:58-99`; `backend/bot/router.py:120` |
| Private-message gate zero-I/O prefilter | `backend/bot/handlers/private_message.py:453-468` |
| Event-task query per message | `backend/ai/task_event_dispatcher.py:143-163`; `task_repository.py:1280-1282` |
| One-query-per-event invariant (tested) | `tests/test_external_call_efficiency.py:300-315` |
| Answer query before reply check | `backend/ai/task_answers.py:105-118`; `task_repository.py:1419-1422` |
| Correlation proof exact; refusal unlogged | `backend/ai/task_contract.py:1282-1308`; `task_answers.py:126-133` |
| Answer resume is one CAS | `task_repository.py:1489-1519` |
| Anti-Edit request counts | `backend/services/anti_edit_delete_service.py` (dedicated vs legacy save paths) |
| One task repository, full write surface | `backend/ai/database/manager.py:64-90`; `task_repository.py:1205, 1284, 1306` |
| Existing cache precedents | `backend/bot/handlers/ai_unified.py:57-73, 259-292`; `backend/services/anti_edit_delete_service.py:340-368` |
| Single wiring of scheduler/coordinator/notifier | `backend/runtime/supervisor.py:508-570` |
| Interval schedule parsing | `backend/ai/scheduling.py:24, 107` |
| Cadence stability (`catch_up_occurrence`) | `backend/ai/scheduling.py:146-163` |
| Static “every N minutes say X” task shape | `tests/test_task_candidate_contract.py:400-445`; `tests/test_task_scheduler.py:8-16` |
| Table/CHECK/index definitions | `supabase/migrations/20260829000001_create_ai_tasks.sql:11-91` |
| No occurrence retention | `task_repository.py:1272, 1330` (only deletions) |
| HTTP/1.1 pin | `backend/db/transport.py:83` |
| Body-only attribution | `backend/observability/egress_attribution.py:1-35, 234-238, 330-410, 748-767` |
| Hard limit present and independent | `backend/services/outbound_bandwidth_service.py:65, 572-620, 934, 956` |

---

## 20. Verification of this investigation and change record

| Check | Result |
|---|---|
| Files modified by this revision | `INVESTIGATION.md` **only** |
| Production code modified | **No** |
| Tests modified or added | **No** |
| Task configuration changed | **No** |
| Task paused, disabled, or re-scheduled | **No** |
| Supabase accessed, SQL executed, schema changed | **No** |
| Telegram RPC, live task execution, deployment | **No** |
| `ROADMAP.md` changed, items removed/reordered/renumbered | **No** |
| `IMPLEMENTATION_REPORT.md` changed | **No** (already carries the upstream investigation-only note) |
| Unrelated working-tree changes | Preserved unchanged |
| Previous report's accurate findings | Preserved (§11, §14, §15 R1/R4/R9/R10) and corrected where contradicted (§14) |
| Conclusions supported by current source | Yes — every factual claim cites a file/function at `2bbc3e3` |
| Tests run | **None.** This task changed no code; no test was executed and no test result is claimed |
| Production measurement | **None.** All byte figures are labelled INFERENCE with their assumptions |

**Limitations stated plainly:** the task's identity, interval value, text
source, notification flags, current health and real traffic share are
**UNKNOWN** and were not obtained. The request counts in §4.3, §7.1, §9 and
§11.6 are derived from source constants and the verified call order; they are
not production measurements. No statement here claims to have executed the
scheduler, observed the task, or measured Supabase, Telegram or Render traffic.

---

**INVESTIGATION COMPLETED.**
**NO IMPLEMENTATION PERFORMED.**
