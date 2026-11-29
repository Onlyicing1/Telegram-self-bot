# Outbound Request Optimization — Focused Source Investigation

**Date:** 2026-11-29

**Repository:** LifeOS / Telegram Self-Bot

**Branch investigated:** `freebuff/f5137e20b1c5761eea04f020`

**Commit investigated:** `89d6d2b7865993e907996823f113a949d573dac7`
(verified equal to `origin/main` at investigation time)

**Scope:** read-only, source-only investigation of the highest-priority outbound
request optimization on the Telegram `NewMessage` path. No production code,
test, schema, SQL, configuration or deployment change was made. No live
Telegram, Supabase, Render or provider request was issued from this workspace.

**Evidence labels**

- **VERIFIED FACT** — established directly from the current source (or a
  supplied, previously recorded observation).
- **INFERENCE** — a conclusion derived from verified facts, with the reasoning
  stated.
- **UNKNOWN** — not established by the available code or telemetry.

**This report replaces the previous `INVESTIGATION.md` entirely.** It keeps the
prior report's still-valid findings where they affect outbound request volume,
corrects the one conclusion that the current code has made obsolete, and focuses
on the per-message request path.

---

## 1. Executive summary

**VERIFIED FACT — every Telegram `NewMessage` still causes one unconditional
PostgREST read, and every owner-authored message causes a second one.**

- `TaskEventDispatcher.handle_event` calls `list_event_tasks` before it knows
  whether the owner has any event task (`backend/ai/task_event_dispatcher.py:143-163`;
  query at `backend/ai/database/task_repository.py:1280-1283`).
- `TaskAnswerResolver.handle_event` calls `list_waiting_answer_occurrences`
  immediately after the owner check — before it checks whether the message is a
  reply at all (`backend/ai/task_answers.py:98-118`; query at
  `backend/ai/database/task_repository.py:1419-1429`).
- Neither read has a cache, a negative-result sentinel, a “has any event task”
  flag, or a local pre-check.

**VERIFIED FACT — all `ai_tasks` writes in the entire backend go through one
process-wide repository instance.** `RepositoryManager` constructs the single
`SupabaseTaskRepository` (`backend/ai/database/manager.py:64-90`), and
`get_task_repository()` returns it (`backend/ai/database/task_repository.py:1876-1886`).
A grep for `table("ai_tasks")` outside `task_repository.py` returns nothing.
This is what makes an in-process write-through invalidation exact rather than
hopeful.

**VERIFIED FACT — Anti-Edit / Anti-Delete is configuration-gated and its state is
already cached.** It performs **zero** PostgREST work per message while
disabled, and **3** requests per eligible private message in dedicated-table
mode (`9` in the legacy shard mode). It is a materially larger per-message
source than the task path **only when enabled**, and its production enabled
state is not observable from this workspace.

**Recommendation (two changes, in this order):**

1. **Reply-target short-circuit in `TaskAnswerResolver`.** Return before the
   query unless `reply_to_message_id` is a positive integer. This is provably
   behaviour-preserving: the correlation proof already requires an exact
   integer match (`backend/ai/task_contract.py:1282-1308`), and the
   `answer_not_correlated` refusal is deliberately unlogged
   (`backend/ai/task_answers.py:126-133`), so no answer, log line, mutation or
   resume can change.
2. **Negative event-task cache with write-through invalidation and a bounded
   TTL.** Remember only “this owner currently has no active event task”; never
   cache task rows themselves. The common case removes one request per message
   and cannot execute a stale, paused or deleted task, because a non-empty
   result is always read fresh.

**INFERENCE — the request-count reduction is large but not yet measured in
production.** Current task-path traffic is `M + O·M` requests per window
(`M` = messages, `O` = owner-authored fraction). After change 1 it is
`M + O·M·R` (`R` = reply fraction among owner messages); after changes 1 and 2
it is `O·M·R` while the owner has no active event tasks. The actual production
`M`, `O` and `R` are **UNKNOWN**, so no percentage is claimed as measured.

**Not recommended in this task:** caching the waiting-answer query result (a
cache miss can silently drop a valid answer), and caching positive event-task
rows without write-through invalidation (a stale definition or paused task can
execute). Both are analysed and rejected below rather than merely omitted.

---

## 2. Verified current request paths

### 2.1 Handler order on `NewMessage`

`backend/bot/handlers/task_events.py:58-99` registers one
`events.NewMessage()` handler (registered once from `backend/bot/router.py:120`)
and runs, in order:

1. `private_message.enforce_incoming` (line 69) — the private-message policy.
2. `TaskAnswerResolver.handle_event` (line 86), if configured.
3. `TaskEventDispatcher.handle_event` (line 97), if configured.

`RuntimeSupervisor` wires both components at startup with the shared repository,
coordinator and notifier (`backend/runtime/supervisor.py:557-568`). Both paths
therefore run in normal production; neither is dormant.

The handler itself is silent: a miss produces no Telegram message and no
user-visible result.

### 2.2 The private-message gate adds no steady-state PostgREST read

**VERIFIED FACT.** `enforce_incoming` has a zero-I/O prefilter: an outgoing
message returns immediately, and a non-private/contradictory event is rejected
before configuration is loaded (`backend/bot/handlers/private_message.py:453-468`).
For an eligible incoming private message it awaits
`private_message_service.ensure_loaded_async()` (line 468), a single-flight
cached load with a bounded five-second retry after failure
(`backend/services/private_message_service.py:884-900`), and then makes a local
decision. Once the configuration is loaded, this gate contributes **0**
PostgREST requests per message.

Its entity resolution is a Telegram RPC, not PostgREST, and is outside this
investigation's target.

### 2.3 `TaskEventDispatcher`: one authoritative event-task read per message

**VERIFIED FACT — the query runs before any existence check.**

`handle_event` validates only `chat_id` (non-zero `int`) and `message_id`
(positive `int`), then executes (`backend/ai/task_event_dispatcher.py:143-163`):

```python
tasks = await self.repository.list_event_tasks(
    self.owner_id, MAX_EVENT_TASKS_PER_MESSAGE
)
```

`MAX_EVENT_TASKS_PER_MESSAGE = 20`. The repository query is
(`backend/ai/database/task_repository.py:1280-1283`):

```python
self._client.table("ai_tasks") \
    .select("*") \
    .eq("owner_id", owner_id) \
    .eq("status", "active") \
    .eq("schedule_type", "event") \
    .order("id") \
    .limit(limit) \
    .execute()
```

There is no cache, no short-circuit for “no event tasks”, and no direction
pre-filter. The result is usually empty, but the HTTP request has already
happened.

**VERIFIED FACT — outgoing messages take the same path.** The handler is
registered with `events.NewMessage()` (no direction filter), and `out` is part
of the trigger context, so event tasks may legitimately trigger on outgoing
messages (`direction: outgoing` or `any`, `backend/ai/task_trigger.py:260-265`).
The query therefore runs for messages in both directions.

**VERIFIED FACT — a matched event costs more, but matching is rare.**

When a trigger matches, `_dispatch` calls `create_occurrence`
(`backend/ai/task_event_dispatcher.py:210`), which re-reads the task
(`get_task`), checks the deterministic occurrence key (`get_occurrence`), and
inserts (`backend/ai/database/task_repository.py:1343-1376`) — three requests —
then `_execute_one` claims through a read plus a CAS update
(`task_event_dispatcher.py:126`; `task_repository.py:1431-1442`). These are
correctness-preserving CAS paths, not the steady-state volume source. The
per-message **read** is the target.

**VERIFIED FACT — the current one-query-per-event behaviour is explicitly
tested.** `tests/test_external_call_efficiency.py:300-315` is titled “the
per-event task query is bounded (documented, unchanged)” and asserts
`repo.event_queries == 2` after two events, with the comment “one authoritative
query per event, never more”. Any future implementation must either preserve
this invariant at the repository boundary or update that test deliberately.

### 2.4 `TaskAnswerResolver`: the query precedes the reply check

**VERIFIED FACT.** `handle_event` validates `chat_id`, then requires
`sender_id == self.owner_id` (`backend/ai/task_answers.py:98-112`), then
immediately executes (`:116-118`):

```python
parked = await self.repository.list_waiting_answer_occurrences(
    self.owner_id, 20
)
```

The repository query is (`backend/ai/database/task_repository.py:1419-1429`):

```python
self._client.table("ai_task_occurrences") \
    .select("*") \
    .eq("owner_id", owner_id) \
    .eq("status", WAITING_ANSWER_STATUS) \
    .order("updated_at") \
    .limit(limit) \
    .execute()
```

`reply_to_message_id` is read from the event, but it is only used **after** the
query, inside the correlation proof. A non-reply message therefore pays a full
database round trip to learn that it cannot be an answer.

**VERIFIED FACT — the correlation proof is exact and already fail-closed.**
`pending_question_correlation_error` requires a real integer
`reply_to_message_id` that equals the stored question's message id, the same
chat id, and the same owner (`backend/ai/task_contract.py:1282-1308`). A `None`,
boolean, non-integer or different target returns `answer_not_correlated`.

**VERIFIED FACT — that particular refusal is deliberately not logged.**
`handle_event` only logs correlation refusals other than `answer_not_correlated`
(`backend/ai/task_answers.py:126-133`). Skipping the query for a message with no
reply target therefore changes neither the result nor the logs.

**VERIFIED FACT — consumption remains a single CAS.** `resume_waiting_for_answer`
moves only a still-parked row (`waiting_answer → retry_pending`), and the
scheduler resumes it (`backend/ai/database/task_repository.py:1489-1519`). One
message consumes at most one occurrence (`MAX_RESUMES_PER_MESSAGE = 1`).

### 2.5 Anti-Edit / Anti-Delete: exact enabled-state mechanism and request count

**VERIFIED FACT — the enabled state is a persisted, per-owner configuration
document, cached in memory.**

- The default is `enabled: False` (`default_state()` in
  `backend/services/anti_edit_delete_service.py`).
- The handler is registered unconditionally (`backend/bot/handlers/anti_edit_delete.py:495`),
  preloads the configuration in the background (`:508`), and on each message
  awaits `ensure_loaded_async()` (`:518`) then returns if `not is_enabled()`
  (`:519`).
- `ensure_loaded_async()` is a single-flight cache: one read per process
  (dedicated `aed_config` row, or the legacy `bot_settings` document), a failed
  read leaves the feature failing closed, and retries are bounded to one per
  five seconds (`backend/services/anti_edit_delete_service.py:340-361`).
- Panel changes write the new state into the same cache and reload explicitly
  (`reload_async`, `:365-368`; `backend/bot/handlers/anti_edit_delete.py:400-412`).
- A duplicate delivery is rejected by the in-memory `already_handled` registry
  (900-second TTL, 1024 entries) **before** any archive read
  (`anti_edit_delete_service.py:1052`).

**VERIFIED FACT — while disabled, this path costs zero PostgREST requests per
message** after the one-time configuration load.

**VERIFIED FACT — while enabled, an eligible private message costs 3 requests
in dedicated-table mode and 9 in legacy shard mode.**

The handler accepts only a confirmed human private chat, in both directions:
a positive `chat_id` that is not Saved Messages, not via a bot, and whose
resolved Telegram `User` has `bot == False`
(`anti_edit_delete_service.py:444-475`, `_is_private_chat` at `:1675-1678`).
For each eligible `NewMessage` it calls `record_message`, which:

1. calls `load_rows_async(force=True)` — one full archive read
   (`anti_edit_delete_service.py:1081`, implementation `:925-956`);
2. inserts the new row and calls `_save_rows` (`:1102`, `:959-971`).

In dedicated mode the save is `aed_save_entries`, which performs an **upsert of
the complete bounded row set** and a **delete of owner rows not in that set**
(`backend/db/client.py:3221-3245`) — two more requests, **3 total**.

In legacy mode the load is one `bot_settings` shard read
(`backend/db/client.py:2906-2931`), and the save performs a
`select` + `update`/`insert` for **each of four shards**
(`backend/db/client.py:2957-2979`; `SHARD_COUNT = 4`) — **9 total**.

Edits (`MessageEdited`) and deletions (`MessageDeleted`) use the same
load-and-replace pattern, so the cost is per archived event, not only per new
message (`anti_edit_delete_service.py:1145-1190` and the deletion path below).

**VERIFIED FACT — the retention worker is the reason the forced read is
currently load-bearing.** `cleanup_expired` deletes expired rows directly
through `aed_delete_entries` (`anti_edit_delete_service.py:1460-1512`,
`:1510`) without updating the service's `_rows` cache. Removing `force=True`
without invalidating that cache could re-upsert an expired row on the next
capture.

**VERIFIED FACT — the feature is not silently disabled by default in code, but
its production state is UNKNOWN.** Only the owner's persisted configuration can
enable it. No production configuration, log or archive size was available.

**Materiality:** when enabled, 3 requests per eligible private message exceeds
the task-event path's 1–2. When disabled, it contributes nothing. This
investigation therefore treats it as a conditional source to measure, not as
the default explanation.

### 2.6 Steady-state request count per message

**VERIFIED FACT (steady state; configuration already loaded; no event trigger
matches; no parked question; AED disabled):**

| Event | Private-message gate | Answer query | Event query | **PostgREST total** |
|---|---|---:|---:|---:|
| Incoming group / channel | 0 | 0 | 1 | **1** |
| Incoming private human | 0 | 0 | 1 | **1** |
| Outgoing (owner-authored), non-reply | 0 | 1 | 1 | **2** |
| Outgoing (owner-authored), reply | 0 | 1 | 1 | **2** |
| Any direction, AED enabled, eligible private human | 0 | as above | as above | **+3** (dedicated) / **+9** (legacy) |

A database failure in either task read is logged and degrades to the in-memory
fallback; it does not retry the HTTP request (`task_repository.py:1279-1283`,
`:1419-1429`; `_run` at `:1179-1188`). There is no per-message retry
amplification.

---

## 3. When event tasks are absent, inactive or unchanged

**VERIFIED FACT — absent.** An event task exists only if the owner created one
through the AI task-creation tool, the Taskloom wizard or the task handler; all
of them persist through `TaskCreationService.create` →
`repository.create_task` (`backend/ai/task_creation.py:585`;
`backend/ai/tools/task.py:577`; `backend/bot/handlers/taskloom.py:1197`).
There is no default event task and no seed data. For an owner who never created
one, every message still performs the query.

**VERIFIED FACT — inactive.** The query returns only `status = 'active'` and
`schedule_type = 'event'`. Paused, completed, failed, expired and deleted tasks
are excluded. Pausing or deleting the last event task therefore turns the
result empty without changing the request cost.

**VERIFIED FACT — unchanged.** A task definition changes only through an
explicit mutation (section 4.2). Between mutations, every message re-reads the
same rows and gets the same result.

**VERIFIED FACT — even with active event tasks, most messages do not match.**
A validated trigger must carry at least one condition
(`backend/ai/task_trigger.py:95-108`), but conditions can be chat-, sender-,
direction-, media-, reply- or mention-based. There is no local pre-check that
can prove “this message cannot match any trigger” without reading the triggers,
so the read is the only source of that knowledge.

**INFERENCE.** The read is therefore a “does anything exist, and what does it
say?” check that is repeated for every message even though its answer changes
only when the owner edits task state. That is exactly the shape a bounded cache
is meant to absorb.

---

## 4. Existing persistence, lifecycle and invalidation architecture

### 4.1 One repository, one process

**VERIFIED FACT.** `RepositoryManager` builds exactly one task repository
(`SupabaseTaskRepository` when Supabase is configured, otherwise
`InMemoryTaskRepository`) (`backend/ai/database/manager.py:64-90`).
`get_task_repository()` returns `get_repository_manager().task`
(`backend/ai/database/task_repository.py:1876-1886`). The scheduler, dispatcher,
answer resolver, task services, handlers and AI tools all obtain that same
instance (`backend/runtime/supervisor.py:510-568`;
`backend/bot/handlers/taskloom.py:91`; `backend/bot/handlers/tasks.py:37`;
`backend/bot/handlers/todo.py:59`; `backend/ai/tools/task_management_tools.py:89`).
The process is a single asyncio runtime (`AGENTS.md` §1/§4). There is no second
writer in the repository, and restart is the only cache-cold event.

### 4.2 Complete `ai_tasks` write surface

**VERIFIED FACT — every write is one of three repository methods:**

| Repository method | Purpose | Entry points |
|---|---|---|
| `create_task` (`task_repository.py:1205`) | insert | `TaskCreationService.create` (`task_creation.py:585`) — AI task tool, Taskloom wizard, tasks handler, todo creation, History wizard |
| `update_task` (`:1284`) | CAS update | `TaskManagementService.set_status` (pause/resume/complete/fail/expire/reopen), `update_definition` (`task_management.py:742-800`; label, schedule type, schedule, timezone, actions, AI instruction, notification destination, `next_run_at`), `edit_todo_title`; scheduler `advance_next_run` (`:1300`); `transition_task` (`:1301`) |
| `delete_task` (`:1306`) | physical delete + occurrence cleanup | `TaskManagementService.delete`; History creation compensation |

`advance_next_run` and `transition_task` delegate to `update_task`; there is no
other `UPDATE`/`INSERT`/`DELETE` against `ai_tasks` anywhere in `backend/`
(verified by grep). `discard_unstarted_occurrences` touches only occurrences.
`create_history_schedule` writes a different table.

**VERIFIED FACT — activation and schedule-type changes are updates.** Resume is
`set_status(..., "active")`; schedule-type changes are `update_definition`, whose
`updates` include `schedule_type`, `schedule`, `timezone`, `actions` and
`ai_instruction` in one CAS write (`backend/ai/task_management.py:768-800`).
Both end at `update_task`, so one invalidation hook covers them.

`set_status` is the single lifecycle writer (pause / resume / complete / fail /
expire / reopen), and it also clears or recomputes `next_run_at` in the same CAS
write (`backend/ai/task_management.py:649-731`).

### 4.3 Occurrence writes relevant to waiting answers

**VERIFIED FACT.** A question is parked by `transition_occurrence(...,
WAITING_ANSWER_STATUS, ...)` from `TaskExecutionCoordinator`
(`backend/ai/task_execution.py:1490-1495`). It is consumed by
`resume_waiting_for_answer` (`backend/ai/database/task_repository.py:1489`),
called only from `TaskAnswerResolver._consume`
(`backend/ai/task_answers.py:234`). Both are methods of the same shared
repository instance.

### 4.4 Degradation and recovery

**VERIFIED FACT.** A failed durable operation marks the repository degraded and
routes subsequent calls to `InMemoryTaskRepository`
(`_mark_fallback`/`_degrade`, `backend/ai/database/task_repository.py:997-1128`);
the next successful durable call clears it (`_mark_supabase_ok`, `:981-993`).
A cache must not serve a durable snapshot while the repository is serving the
fallback store, and vice versa.

### 4.5 Existing cache patterns that can be reused

**VERIFIED FACT — three in-repo precedents, no new architecture needed:**

| Pattern | Location | Shape |
|---|---|---|
| TTL snapshot + explicit invalidate | `backend/bot/handlers/ai_unified.py:57-73`, `:259-292` | `_trigger_cache` with `_CACHE_TTL = 30.0`; `invalidate_config_cache()` after an interactive settings change |
| Single-flight load + bounded failure retry | `backend/services/anti_edit_delete_service.py:340-368`; `backend/services/private_message_service.py:884-916` | `ensure_loaded_async()` / `reload_async()`; `_LOAD_RETRY_SECONDS = 5.0` |
| Bounded in-memory idempotency registry | `backend/services/anti_edit_delete_service.py:143-145` | 900-second TTL, 1024 entries |

The codebase already accepts a short-lived cached snapshot for configuration
that changes rarely, with an explicit invalidation call on the mutation path.
No task-state cache exists today.

### 4.6 Runtime lifecycle

**VERIFIED FACT.** Caches are module/repository state in the bot process. They
are empty on every restart, which is a safe cold state (the first message
queries). There is no cross-process invalidation mechanism anywhere in this
repository, and none is proposed.

---

## 5. Prior findings retained, corrected or still unknown

**Retained VERIFIED FACTS (still true at `89d6d2b`):**

- PostgREST is pinned to HTTP/1.1, so repeated authentication headers are not
  HPACK-compressed (`backend/db/transport.py:1-27`, `:71-84`, `:100-124`).
- The attribution counter measures request **bodies** only: a bodyless `GET`
  is recorded as an exact zero-byte operation, and headers, TLS, TCP/IP and
  MTProto framing are outside it (`backend/observability/egress_attribution.py:1-35`,
  `:234-238`, `:748-767`). `unmeasured_operations = 0` therefore does **not**
  mean every outbound byte was measured.
- These two task reads have no retry loop (`task_repository.py:1179-1188`).
- The periodic baseline is small relative to per-message traffic: the task
  scheduler wakes at most every 60 seconds and performs a handful of reads
  (`backend/ai/task_scheduler.py:23`, `:448-466`; queries at
  `task_repository.py:1256-1267`, `:1409-1417`); the dashboard polls a few
  endpoints; `/api/db/stats` is **not** a PostgREST N+1 because session and
  message repositories are in-memory even with Supabase
  (`backend/ai/database/manager.py:64-68`).
- The reported Render source split was NAT ≈ 99.8% / HTTP ≈ 0.2%, and the
  source diagnostic does not zero-fill missing hours. That observation is
  carried forward unchanged.

**Corrected — the previous report's hard-limit verdict is obsolete.** The prior
report concluded that there was no independent 100%-of-effective hard cap. That
is no longer true: current `main` defines
`MONTHLY_HARD_LIMIT_BYTES = MONTHLY_TARGET_BYTES` (4,000,000,000)
(`backend/services/outbound_bandwidth_service.py:65`) and an independent
`_assert_monthly_hard_limit` (`:572-620`) that runs before the staged policy in
both the async and sync action paths (`:934`, `:956`). The 4 GB stop now exists
for governed non-text payloads. It still does **not** govern PostgREST reads,
Telegram RPCs or any traffic that never calls the governor; the request-volume
work in this report is therefore orthogonal and remains necessary.

**Still UNKNOWN:**

- Production messages per minute, the owner-authored fraction and the reply
  fraction.
- Whether Anti-Edit / Anti-Delete is enabled and how large its archive is.
- The deployed commit on Render (the local HEAD is verified, the running build
  is not).
- Actual per-request header size and the true PostgREST share of NAT.
- Whether two service instances ever overlap during a deploy (the only
  plausible external-writer window for a write-through cache).

---

## 6. Ranked optimization candidates

Ranking criteria, in order: expected reduction in request count, safety and
correctness risk, implementation complexity, preservation of user-visible
functionality.

### C1 — Reply-target short-circuit in `TaskAnswerResolver` (rank 1)

**Current pattern.** Every owner-authored message with a valid `chat_id`
executes `list_waiting_answer_occurrences` before checking
`reply_to_message_id` (section 2.4). A non-reply pays one request for a
guaranteed `False`.

**Proposed change.** After the existing chat-id and owner checks, return
`False` unless `reply_to_message_id` is an `int`, not a `bool`, and positive;
only then query. No other line changes.

**Why it is safe (VERIFIED).** The correlation proof requires an exact integer
match against the stored question message id (`task_contract.py:1302-1307`).
Any other value produces `answer_not_correlated`; that refusal is explicitly
not logged (`task_answers.py:126-133`); no state is mutated before `_consume`;
and `_consume` is reached only after a successful correlation. Therefore the
skipped case and the queried case have identical observable behaviour.

**Invalidation / consistency.** None required. The short-circuit does not cache
anything and cannot serve stale data.

**Failure modes.** None identified. A legitimate answer is a reply to the
question message by contract, so it always carries a reply target. A forum
topic header that names a non-question id behaves exactly as today (it is
rejected by correlation either way).

**Measurement.** Count `supabase_rest` operations before/after and compare with
the owner non-reply message count. A focused test with a counting fake should
assert zero repository calls for a non-reply and one for a reply.

**Expected reduction (INFERENCE).** `O·(1 − R)·M` requests per window. For
`O = 0.5`, `R = 0.3` that is `0.35·M`; for `O = 1`, `R = 0.5` it is `0.5·M`.
This is the only candidate with no new state.

### C2 — Negative event-task cache with write-through invalidation (rank 2)

**Current pattern.** One `list_event_tasks` `GET` per message, including
outgoing messages, whether or not any event task exists or is active
(section 2.3).

**Proposed change.** In `SupabaseTaskRepository`, remember a per-owner
“no active event task as of this instant” deadline. While it is valid and the
repository is not degraded, `list_event_tasks` returns `[]` without HTTP. On a
real query that returns rows, cache nothing. Invalidate the entry on every
`create_task`, `update_task`, `delete_task`, and on fallback transitions.

**Why negative-only.** It never serves a task **definition** from cache, so it
cannot execute a stale action snapshot, a stale version, a paused task or a
deleted task. The worst case is that an event task created by a process other
than this one is not seen until the TTL expires. That is a delayed first
trigger, not a wrong execution.

**Invalidation requirements (VERIFIED surface).**

| Trigger | Hook |
|---|---|
| Task created (AI tool, wizard, handler, todo, History) | `create_task` |
| Paused / resumed / completed / failed / expired / reopened | `update_task` via `set_status` |
| Definition or schedule-type edited | `update_task` via `update_definition` |
| Todo renamed | `update_task` via `edit_todo_title` |
| Scheduler advanced a boundary | `update_task` via `advance_next_run` |
| Task deleted / History compensation | `delete_task` |
| Durable → fallback or fallback → durable | `_mark_fallback` / store transition |
| Process restart | cache is empty; first message queries |
| External writer / another instance | bounded TTL |

A TTL in the range of the existing 30-second `ai_config` cache is the natural
choice; it is a design parameter, not a measured production value. A cold or
invalidated cache must always query.

**Failure modes.** (a) A future write path that bypasses `create_task` /
`update_task` / `delete_task` would not invalidate — mitigated by the TTL and
by keeping the hook in the repository rather than in each caller. (b) An
external writer (manual SQL, a second instance) is delayed by at most the TTL.
(c) Serving the cache while the repository is degraded would hide fallback
tasks — mitigated by bypassing the cache whenever fallback is active and
clearing it on transition.

**Measurement.** The `[RENDER_EGRESS]` summary already reports
`operation_count` per category. Compare `supabase_rest` operations per five
minutes against the Telegram message count before/after, with no other change
in the same window.

**Expected reduction (INFERENCE).** Up to `M` requests per window (one per
message) while the owner has no active event task, plus one query per task
mutation. Zero while active event tasks exist. In the common single-owner
deployment with no event automation, this removes the entire unconditional
per-message read.

**Implementation note.** Placing the cache in the repository, not the
dispatcher, preserves the existing dispatcher contract and keeps
`tests/test_external_call_efficiency.py:300-315` valid (its fake repository has
no cache, and the dispatcher still performs one logical repository query per
event). The dispatcher remains unchanged.

### C3 — Positive event-task snapshot cache (rank 3, conditional)

**Current pattern.** Same query as C2, but with a non-empty result.

**Proposed change.** Cache the returned task records per owner with
write-through invalidation and a TTL. This removes the request even when event
tasks exist.

**Why it ranks below C2.** It can serve a stale definition: the dispatcher uses
the cached `version` and `actions` to create an occurrence snapshot
(`task_event_dispatcher.py:205-217`), so a missed invalidation can execute an
old action set, and a paused or deleted task can still fire until the TTL
expires. The exposure is bounded but real, and the benefit over C2 exists only
for owners who actually use event automation.

**Required safeguards if pursued.** Cache only successful durable reads; never
cache while degraded; copy records rather than sharing mutable objects;
invalidate on the exact write surface in section 4.2; keep the TTL; and add
tests for each mutation path. Do not implement this before C1 and C2 are
measured.

### C4 — Waiting-answer cache or correlation index (rank 4, not recommended)

**Options considered.**

1. A TTL negative cache of “no parked questions”, invalidated on the park write
   and on resume.
2. An in-memory `(chat_id, question_message_id) → (task_id, occurrence_key)`
   index, hydrated from the database on first use and updated when a question
   is parked.

**Why not recommended.** After C1, the only remaining owner-message queries are
replies, so the incremental benefit is small. More importantly, every variant
has the same unacceptable failure mode: a cache or index that is cold, stale or
unaware of a park write makes the resolver return `False` for a valid answer,
and the question silently stays parked forever. That is precisely the failure
the task forbids. The existing design is deliberately durable and
database-authoritative (`task_answers.py` module doc), and a reply to an
already-answered checkpoint must match no parked row.

**If it is ever revisited, the minimum contract is:** a cold cache always
queries; the cache is hydrated before its first use after restart; every park
(`transition_occurrence` to `waiting_answer`) registers the target; every
successful resume removes it; a cache miss may only add a query, never suppress
one; and the TTL is short. Even then, it should be measured against C1 first,
because C1 already removes the non-reply majority at zero risk.

### C5 — Anti-Edit per-capture read elimination and conditional prune (rank 5, conditional)

**Current pattern.** When enabled: one forced archive read + one full-set
upsert + one prune delete per eligible private message in dedicated mode
(3 requests); one shard read + four select/write pairs in legacy mode (9).

**Proposed change (without disabling the feature).**

1. Use the archive cache that `_save_rows` already maintains instead of
   `force=True`; the lock in `record_message` serialises in-process writers.
2. Skip the prune `DELETE` when the row set did not shrink.
3. Make the retention worker invalidate the service cache after its direct
   `aed_delete_entries` sweep.

**Result.** 3 → 1 request per capture in the common no-prune case (and 3 → 2
when a version is trimmed); legacy 9 → 2. The archive remains correct because
every in-process mutation still updates the cache through `_save_rows`.

**Risks.** The forced read currently protects against exactly one thing: the
retention worker deleting rows behind the cache (`cleanup_expired`,
`anti_edit_delete_service.py:1510`). Without the invalidation in step 3, an
expired row could be resurrected by the next capture. This is a user-visible
archive-correctness risk, which is why the candidate ranks below the task-path
changes and why it is conditional on the feature actually being enabled in
production.

**Measurement.** Count `supabase_rest` operations while the feature is enabled
and compare with eligible private messages. Production enabled state is
currently UNKNOWN.

### C6 — Remove the redundant task read in `create_occurrence` (rank 6, micro)

`create_occurrence` re-reads the task (`get_task`) even though the dispatcher
already holds an owner-scoped active task read moments earlier
(`task_repository.py:1343-1348`). Passing the known task through, or accepting
its id/version as a validated argument, would remove one request **per matched
event**. Matching is rare, the change touches a correctness-sensitive CAS path,
and it does not affect the per-message cost. Not worth doing in isolation.

### C7 — Narrow the `SELECT *` payloads (rank 7, payload-only)

Both per-message queries select every column. `list_waiting_answer_occurrences`
returns up to 20 full occurrence rows, including `action_snapshot` and
metadata, on every owner message while a question is parked. That can be a
material **payload** even though it is one request.

A projection is not a drop-in change: `_task_from_row` requires label, timezone,
notification destination, schedule and actions, and `_occurrence_from_row`
validates the full row. A lighter record type would be needed. This does not
reduce request count and should follow the request-count work; it is recorded
as a measurement follow-up, not a recommended first change.

### Non-candidates (verified as already fine)

- **Private-message gate:** cached configuration, zero-I/O prefilter
  (section 2.2).
- **Scheduler / dashboard / heartbeat baseline:** small, bounded and not
  per-message (section 5).
- **Retry amplification:** none on these read paths (section 2.6).
- **Disabling Anti-Edit / Anti-Delete:** explicitly rejected. When disabled it
  already costs nothing; when enabled its state is cached and its cost is
  addressed by C5, not by removing the capability.

---

## 7. Recommendation

**Implement C1 first, then C2.** Both are small changes in existing files, add
no new scheduler, executor, runtime, update loop or resource-management
architecture, and leave every task feature intact.

1. **C1** is provably behaviour-preserving and needs no invalidation. It removes
   one request from every owner-authored non-reply message.
2. **C2** removes the unconditional event-task read in the common state where no
   active event task exists. Keeping it negative-only means no task definition
   is ever served stale; the only residual risk is a TTL-bounded delay for a
   task created by something other than this process.

**Do not** cache waiting-answer occurrences (C4) and **do not** cache positive
event-task rows (C3) until C1/C2 are measured and the invalidation tests exist.
**Do not** change Anti-Edit unless production shows it enabled (C5).

**Expected combined reduction (INFERENCE, not measured):**

Let `M` = messages per window, `O` = owner-authored fraction, `R` = reply
fraction among owner messages. Task-path requests:

| State | Requests per window |
|---|---:|
| Today | `M + O·M` |
| After C1 | `M + O·M·R` |
| After C1 + C2 (no active event tasks) | `O·M·R` (+ one query per task mutation / TTL refresh) |

| `O` | `R` | Today | After C1 | After C1+C2 | Reduction vs today |
|---:|---:|---:|---:|---:|---:|
| 0.0 | — | 1.00·M | 1.00·M | 0.00·M | 100% |
| 0.3 | 0.5 | 1.30·M | 1.15·M | 0.15·M | 88% |
| 0.5 | 0.3 | 1.50·M | 1.15·M | 0.15·M | 90% |
| 1.0 | 0.5 | 2.00·M | 1.50·M | 0.50·M | 75% |

These are request-count estimates derived from the verified path, not a
production measurement. The previously observed 2,300–2,600 operations per
five minutes is consistent with a per-message path of this shape, but the
message rate, owner share, reply share and Anti-Edit state are UNKNOWN, so the
observed total cannot be apportioned from this workspace.

**Why not a larger redesign.** A single “event snapshot” query, a batched
endpoint, a Realtime subscription, a second cache service or a new scheduler
would all add architecture the task forbids. The existing repository already
owns the complete write surface, so a negative sentinel plus a short-circuit
captures most of the available reduction with the least new state.

---

## 8. Measurement plan (for the implementation that follows this report)

**What exists today.**

- `[RENDER_EGRESS]` summaries report, per category and label,
  `operation_count`, `exact_payload_bytes`, `estimated_payload_bytes`,
  `unmeasured_operations` and failures
  (`backend/observability/egress_attribution.py:330-410`).
- PostgREST is recorded under `supabase_rest` / `postgrest`
  (`backend/db/transport.py:78-84`; category constant at
  `egress_attribution.py:79`). There is **no per-call-site label**; all
  PostgREST requests share one bucket.
- The counter is process-local and restart-scoped, and it is enabled only by
  `RENDER_EGRESS_ATTRIBUTION=1`.

**How to measure the change.**

1. Compare `supabase_rest` `operation_count` per five minutes before and after
   on a comparable workload, together with the Telegram message count for the
   same window. The expected signature is one fewer operation per message while
   no event tasks exist, and one fewer per owner non-reply message.
2. Count requests per message, not bytes. A bodyless `GET` is recorded as zero
   body bytes by design, so a request-count win can look like “no byte change”.
3. If per-call-site attribution is needed, add a bounded label at the call site
   (an instrumentation change, not part of this investigation). Do not infer
   call-site counts from the existing single bucket.
4. Treat `exact_payload_bytes` as measured **request-body** bytes, not wire
   bytes. Headers, TLS, TCP/IP, retransmissions and MTProto framing are outside
   it, and Render NAT includes all of them.

**What must not be claimed without measurement:** a percentage of the Render
NAT total, a byte saving, or a production request-count reduction.

---

## 9. What was verified, what was not

**Verified in this investigation.**

- The handler order and the unconditional nature of both task reads.
- The exact SQL/PostgREST filters, ordering, limits and `SELECT *`.
- The owner gate, the reply correlation contract and the unlogged refusal.
- The complete `ai_tasks` write surface and the single repository instance.
- The Anti-Edit enabled-state cache, the exact 3/9 request sequences, the
  duplicate short-circuit and the retention-worker bypass.
- The fallback transition and the three existing cache/invalidation patterns.
- The correction of the prior hard-limit conclusion against current code.

**Not verified.**

- No production message rate, owner/reply share, or Anti-Edit state.
- No live request capture, no header-size measurement, no wire-byte count.
- No Render, Supabase, Telegram or provider call was made.
- No test was executed for this report; it is source-only.
- The running Render commit is not known; only the repository HEAD
  (`89d6d2b`) was verified.

---

## 10. Files inspected

**Event and task paths**

- `backend/bot/handlers/task_events.py`
- `backend/ai/task_event_dispatcher.py`
- `backend/ai/task_answers.py`
- `backend/ai/task_trigger.py`
- `backend/ai/task_contract.py`
- `backend/ai/task_execution.py`
- `backend/ai/task_scheduler.py`
- `backend/ai/task_creation.py`
- `backend/ai/task_management.py`
- `backend/ai/database/task_repository.py`
- `backend/ai/database/manager.py`
- `backend/ai/tools/task.py`
- `backend/ai/tools/task_management_tools.py`
- `backend/bot/handlers/taskloom.py`
- `backend/bot/handlers/tasks.py`
- `backend/bot/handlers/todo.py`
- `backend/runtime/supervisor.py`
- `backend/bot/router.py`

**Anti-Edit / Anti-Delete**

- `backend/bot/handlers/anti_edit_delete.py`
- `backend/services/anti_edit_delete_service.py`
- `backend/db/client.py` (AED store, shard and dedicated-table functions)
- `supabase/migrations/20261017000001_create_anti_edit_delete_tables.sql`
  (schema existence only)

**Per-message gate and database transport**

- `backend/bot/handlers/private_message.py`
- `backend/services/private_message_service.py`
- `backend/db/transport.py`
- `backend/observability/egress_attribution.py`
- `backend/bot/handlers/ai_unified.py` (cache precedent)

**Schema and tests**

- `supabase/migrations/20260829000001_create_ai_tasks.sql`
- `supabase/migrations/20260904000001_add_event_schedule_type.sql`
- `tests/test_external_call_efficiency.py`

**Bandwidth (correction only)**

- `backend/services/outbound_bandwidth_service.py`

---

## 11. Change record

**Only `INVESTIGATION.md` was replaced by this report.** `IMPLEMENTATION_REPORT.md`
was updated with an explicit “investigation only — no implementation” note.

No production code, test, configuration, dependency, database migration, SQL,
Supabase state, Render setting or deployment was changed. No live request was
made.
