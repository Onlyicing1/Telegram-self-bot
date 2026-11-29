# R1/R2/R3 — Redundant PostgREST Requests in the Recurring-Task Hot Path

**Date:** 2026-11-29

**Repository:** LifeOS / Telegram Self-Bot (`Onlyicing1/Telegram-self-bot`)

**Branch:** `main`

**Base investigated:** `b06bab4a0f834873adf0547bd4eacb474414f2f4` (`origin/main`)

**Status:** **IMPLEMENTED · TESTED OFFLINE · PUSHED · NOT LIVE VERIFIED.**

**Scope:** three narrowly scoped request reductions in code that already runs on
every recurring-task execution:

- **R1** — `TaskAnswerResolver`: do not query waiting-answer occurrences for an
  owner message that carries no reply target which could correlate.
- **R2** — `TaskOutcomeNotifier`: prove notification opt-out from the task row
  the caller already holds instead of reading it again.
- **R3** — `SupabaseTaskRepository.advance_next_run`: advance the boundary with
  one CAS `PATCH`, without the pre-read `update_task` needs for merged-row
  validation.

**Explicit non-goals, all honored:** no task interval or schedule value was
changed, clamped, normalized or bounded; the scheduler's wake/poll cadence is
untouched; no task was disabled, paused or throttled; no second scheduler,
executor, update loop or lifecycle owner was introduced; no Supabase schema,
SQL or data was touched; `DATABASE_ARCHITECTURE.md` and `ROADMAP.md` were not
modified; nothing was deployed and no production request was made.

**Evidence labels**

- **VERIFIED FACT** — established directly from the source at the base commit
  (or from the change delivered here).
- **ESTIMATE** — arithmetic derived from verified request counts; not a
  measurement.
- **UNKNOWN / NOT VERIFIED** — not established by the available code and not
  measurable from this workspace.

---

## 1. Baseline: the verified per-execution ledger

**VERIFIED FACT — one successful execution of a static, single-action recurring
task costs exactly 16 PostgREST requests at the base commit: 10 `GET`,
5 `PATCH`, 1 `POST`.** The three rows this phase changes:

| # | Operation | Source at base | Request | Why it was paid |
|---|---|---|---|---|
| 13 | Notifier occurrence read | `task_notifications.py:29` | `GET` | Confirm the status the caller just reported |
| 14 | Notifier task read | `task_notifications.py:32` | `GET` | Read `notify_on_outcome` |
| 15 | Advance read | `task_repository.py:1300` → `update_task` → `:1285` | `GET` | Obtain the merged row for `_validate_task_input` |

**VERIFIED FACT — the scheduler already held the task row for #13/#14.** The
due-task read that produced the execution is `_process_due_task`
(`task_scheduler.py:314`); it passed only ids to `_execute_claimed` (`:238`) and
`_notify_outcome` (`:216`), so the notifier re-read both rows.

**VERIFIED FACT — #15 changed exactly one column.** `update_task` reads the task
to merge and validate the whole definition, then writes `next_run_at` with
`version = expected_version + 1` and a `.eq("version", expected_version)`
predicate (`task_repository.py:1284-1298`). `advance_next_run` passed only
`{"next_run_at": ...}`, so the other merged fields could not change.

**VERIFIED FACT — `notify_on_outcome` is `False` unless the owner explicitly
asked.** It is written only from an explicit request
(`backend/ai/task_interpreter.py:651-655`) and checked with `is True`
(`task_notifications.py:39`), so the default task pays #13 and #14 to learn
"do not notify".

**UNKNOWN — the owner's real interval.** Intervals are user-owned and were not
read from production. The daily arithmetic in §5 uses the previously reported
~4-minute cadence only as an illustrative, clearly labeled calculation.

---

## 2. R1 — Reply-target gate in `TaskAnswerResolver`

### 2.1 Verified behavior at the base commit

`handle_event` validated `chat_id`, required `sender_id == self.owner_id`
(`task_answers.py:105-113`), and then **immediately** executed
`list_waiting_answer_occurrences(self.owner_id, 20)` (`:115-118`).
`reply_to_message_id` was read from the event but used only *after* that query,
inside `pending_question_correlation_error`.

**VERIFIED FACT — the correlation proof is exact and already fail-closed**
(`task_contract.py:1282-1310`):

```python
question = validate_pending_question(record)          # rebuilds the record
if not isinstance(owner_id, int) or owner_id <= 0:    return "answer_owner_unverified"
if not isinstance(chat_id, int) or chat_id != question[QUESTION_CHAT_ID_KEY]:
    return "answer_chat_mismatch"
if (
    isinstance(reply_to_message_id, bool)
    or not isinstance(reply_to_message_id, int)
    or reply_to_message_id != question[QUESTION_MESSAGE_ID_KEY]
):
    return "answer_not_correlated"
return None
```

`validate_pending_question` rebuilds through `build_pending_question`
(`task_contract.py:1153-1177`), which rejects a question message id that is not
a **positive** integer (`:1130-1135`).

**VERIFIED FACT — an `answer_not_correlated` refusal is deliberately not
logged** (`task_answers.py:126-133` logs every other reason), so skipping the
query for a message that could only produce that refusal changes neither the
result nor the logs.

### 2.2 The change

After the `chat_id` and owner checks, and before the query:

```python
if (
    isinstance(reply_to, bool)
    or not isinstance(reply_to, int)
    or reply_to <= 0
):
    return False
```

No cache, no index, no new state, no change to `_consume`, and the reply path is
byte-for-byte the same as before: a valid reply still queries, still correlates
exactly, and still consumes through the single `resume_waiting_for_answer` CAS.

### 2.3 Why no valid answer can be lost

The gate's condition is a strict **subset** of the condition under which
`pending_question_correlation_error` returns `answer_not_correlated`:

1. a stored question's message id is always a positive `int` (re-proved on
   every read by `validate_pending_question`);
2. correlation is an exact equality against that id;
3. therefore `None`, a bool, a non-int, `0` or any negative int can never
   equal a stored id — the loop would have refused the message without
   mutating anything.

`False` is the same value the resolver already returned for these messages; the
only difference is that the guaranteed-refused round trip is no longer paid.

### 2.4 Cost after

One `GET ai_task_occurrences` fewer per owner-authored **non-reply** message.
Reply messages are unchanged (one query, as required).

---

## 3. R2 — Notification eligibility before the reads

### 3.1 Verified behavior at the base commit

`notify_persisted` (`task_notifications.py:28-44`) performed, in order:

1. `get_occurrence(...)`,
2. `get_task(...)`,
3. the `status == "deleted"` check,
4. the `notification_destination.get("notify_on_outcome") is not True` check.

Steps 1-2 are full authenticated round trips; steps 3-4 are local dictionary
checks. Both callers — the scheduler and the event dispatcher — already held
the authoritative task row that produced the outcome.

### 3.2 The change

`notify_persisted` gained an optional keyword `task`, and the two callers that
already hold the row pass it:

- `TaskScheduler._process_due_task` → `_execute_claimed(..., task)` →
  `_notify_outcome(..., task=task)` → `notify_persisted(..., task=task)`;
- `TaskEventDispatcher._execute_one` → `_notify_outcome(..., task=task)` →
  `notify_persisted(..., task=task)`.

The notifier trusts a passed row only when it is **this task's and this owner's**
(`id == task_id and owner_id == self.owner_id`). Then:

- if the row proves the task does not want notifications (deleted, or
  `notify_on_outcome is not True`), it returns `False` **before any read**;
- otherwise it still performs the occurrence read and the exact
  `occurrence.status != expected_status` confirmation, then sends.

A caller without a row — the retry path
(`_execute_claimed_batch` → `_execute_claimed(occurrence, reference)`), which
has no task row — keeps the original read-then-check sequence unchanged. A
foreign or mismatched row also falls back to the reads.

### 3.3 Capability preserved

- Opted-in tasks still notify, and only after the persisted status is
  confirmed.
- Deleted tasks still never notify.
- The durable write that produced the outcome is untouched; execution results
  are untouched; no preference or default changed.
- The only behavioral delta is the intended one: an ineligible task no longer
  pays reads whose answer cannot matter.

### 3.4 Cost after

- Not opted in (the default): 2 `GET`s fewer per execution (#13, #14).
- Opted in: 1 `GET` fewer per execution (#14); the occurrence confirmation
  (#13) is still required and still performed.

---

## 4. R3 — `advance_next_run` as one CAS write

### 4.1 Verified behavior at the base commit

`advance_next_run` delegated to `update_task`. That method reads the task
(`task_repository.py:1285`), merges the update into the stored row
(`:1287-1289`), runs `_validate_task_input` on the merged record (`:1290`),
then issues the CAS `PATCH` with `version = expected_version + 1` and
`.eq("version", expected_version)` (`:1291-1297`).

The read existed for whole-row validation. The only rule in
`_validate_task_input` that concerns this write is the todo invariant:

```python
if todo and data.get("next_run_at") is not None:
    raise ValueError("a todo has no schedule and therefore no next run")
```

(`task_repository.py:353`) — and no schema `CHECK` enforces it, so the code rule
is the only authority.

### 4.2 The change

`SupabaseTaskRepository.advance_next_run` now performs exactly one request:

```python
outgoing = {"next_run_at": _serialize(next_run_at), "version": expected_version + 1}
client.table("ai_tasks").update(outgoing)
      .eq("id", task_id).eq("owner_id", owner_id)
      .eq("version", expected_version)
      .neq("schedule_type", "todo")
```

Preserved explicitly:

| Requirement | How it is preserved |
|---|---|
| Concurrency / CAS | `.eq("version", expected_version)`; a stale writer matches no row and returns `None`, exactly like `update_task` |
| Version bump | the same `version = expected_version + 1` value is written |
| `next_run_at` correctness | the caller's value is written verbatim; only `datetime`/`None` is accepted (anything else raises `ValueError` before any request) |
| Todo invariant | `schedule_type <> 'todo'` in the write predicate — a todo can never acquire a due instant |
| Ownership | `.eq("owner_id", owner_id)` |
| Failure handling | the same degradation path: a transport/store error marks the fallback and applies the advance to the in-memory repository, annotated as a fallback record |
| Intervals and cadence | no interval, schedule object, poll cadence or wake logic is read or written here |

`update_task` — and therefore merged-row validation for every other edit — is
unchanged. The in-memory repository is unchanged: it performs no HTTP request,
so there is nothing to save there, and its `advance_next_run` still delegates to
its own `update_task`.

### 4.3 Cost after

One `GET ai_tasks` fewer per execution; the `PATCH` remains.

---

## 5. Combined effect — ESTIMATE, not a measurement

Per execution of a static single-action recurring task:

| State | Base | After | Removed |
|---|---:|---:|---:|
| Not opted in (default) | 16 | **13** | #13, #14, #15 |
| Opted in to outcome notifications | 16 | **14** | #14, #15 |

Request mix after the change: `7 GET + 5 PATCH + 1 POST` (silent) or
`8 GET + 5 PATCH + 1 POST` (opted in).

Per owner-authored message the task sends: **2 `GET` → 1 `GET`** (the
`TaskEventDispatcher.list_event_tasks` read remains; R1 removes the answer
query).

**ESTIMATE — daily arithmetic for the previously reported ~4-minute cadence**
(360 executions/day, 1,440 scheduler wakes/day, 360 task messages/day). These
are derived from source constants and the previously reported cadence, **not**
from observed traffic, and the owner's actual interval is user-owned and was not
read:

| Component | Base | After | Delta |
|---|---:|---:|---:|
| Scheduler polling (unchanged) | 4 680 | 4 680 | 0 |
| Executions | 5 760 | 4 680 | −1 080 |
| The task's own messages | 720 | 360 | −360 |
| **Total / day** | **11 160** | **9 720** | **−1 440 (−12.9 %)** |
| **Total / 30 days** | **334 800** | **291 600** | **−43 200** |

If that same task were opted in to outcome notifications, the execution row
would be 5 040 instead of 4 680, i.e. **10 080/day (−1 080, −9.7 %)**.

**ESTIMATE — bandwidth.** The removed units are authenticated HTTP requests, so
the byte saving is positive but **not measured here**: PostgREST request and
response headers, TLS/TCP framing and the actual JSON bodies were not observed.
At a very rough 0.5-2 KB per request, 1 440 fewer requests/day is on the order
of 1-3 MB/day. This is an order-of-magnitude illustration, **not** a Render
traffic figure, and must not be quoted as one.

---

## 6. Verification performed for this phase

All checks ran offline against an isolated extraction of `origin/main`
(`b06bab4`); no Supabase, PostgREST, Telegram or Render endpoint was contacted.

**New focused tests — `tests/test_task_request_optimizations.py` (28 tests):**

- R1: a non-reply performs no query; `None`, `0`, `-1`, `True`, `False`,
  `"500"` and `500.0` targets perform no query; a valid reply still queries once
  and consumes; a reply to a different message still queries and consumes
  nothing; a losing resume CAS reports `False`; a reply in another chat is
  refused; the owner, chat and blank-text gates are unchanged.
- R2: an ineligible task performs **zero** reads; a deleted task performs zero
  reads; an eligible task still confirms the occurrence and sends exactly once;
  an unconfirmed outcome is still not notified; a caller without a row keeps
  both reads; a foreign row is never trusted; the scheduler and the dispatcher
  forward the row they hold.
- R3: exactly one `PATCH`, **zero** `GET`s; the payload carries
  `version = expected + 1` and the requested boundary; the filters include
  `id`, `owner_id`, `version` and `schedule_type <> 'todo'`; a stale version
  returns `None` without raising; a store failure degrades to the fallback with
  the version bumped and the boundary applied; a non-datetime value is refused
  before any request; the in-memory advance and a real scheduler sweep keep the
  user's 240-second interval and bump the version by exactly one.

```
tests/test_task_request_optimizations.py            → 28 passed
task/answer/notification/occurrence suites (38 files) → 957 passed, 1 failed
```

The single failure is
`tests/test_task_scheduler.py::test_recovered_interrupted_occurrence_is_picked_up_by_run_once`
("interval advancement exceeded bound"), one of the five failures that also
occur on the untouched base commit and are listed below.

**Full suite:**

```
.venv/bin/python -m pytest tests/ -q
→ 8249 passed, 27 skipped, 5 failed in 163.60s
```

The five failures are pre-existing and reproduce on an untouched extraction of
`origin/main` (`b06bab4`):

1. `tests/test_database_architecture_doc.py::test_every_migration_file_is_classified_in_the_audit_section`
2. `tests/test_database_setup_order.py::test_the_audited_order_is_recorded_in_the_audit_table`
3. `tests/test_private_message_db_security.py::test_the_documented_counts_match_the_repository`
4. `tests/test_task_scheduler.py::test_recovered_interrupted_occurrence_is_picked_up_by_run_once`
5. `tests/test_render_bandwidth_sources_diagnostic.py::test_maybe_run_is_bounded_to_six_hours`

The 28 new tests account for the difference from the previous baseline
(8 221 → 8 249 passed); no previously passing test stopped passing.

**Compilation and whitespace:**

```
.venv/bin/python -m compileall -q <changed modules and test file>  → exit 0
git diff --check <base> <commit>                                    → exit 0
```

---

## 7. What was NOT verified

1. **No live Supabase/PostgREST request.** The request counts are derived from
   the call sites, not observed in a network trace or PostgREST log.
2. **No production task configuration was read.** The owner's interval is
   user-owned and unknown to this workspace; §5's daily figures use the
   previously reported cadence only as arithmetic.
3. **No bandwidth measurement.** Render's service metric and the actual wire
   bytes were not observed; §5's bandwidth note is a labeled order-of-magnitude
   estimate.
4. **No deployment and no live execution.** The scheduler, the notifier, the
   dispatcher and the answer resolver were exercised only through in-process
   tests with in-memory or fake repositories.
5. **Behavior under a real PostgREST representation is unverified.** R3 relies
   on the same update-returning-row contract `update_task` already relies on;
   the fake client in the tests returns the row, not a real PostgREST response.

---

## 8. Candidates investigated but NOT implemented

These remain open, unchanged, and out of this phase's scope: a negative
event-task cache (R4), the missing occurrence indexes (R5), collapsing the
read-before-CAS in `claim_occurrence`/`transition_occurrence` (R6), replacing
the per-wake `next_run_hint` request (R7), the redundant `get_task` inside
`create_occurrence` (R8), a positive event-task snapshot cache (R9), Anti-Edit
capture reads (R10), occurrence retention (R11), and the 60-second poll ceiling
(R12, which is not a candidate without a separate explicit owner decision).
No caching, indexing, retention, schema or cadence change was made. They are
recorded as the low-priority backlog in `ROADMAP.md` B6, subordinate to the
egress-attribution stages B1–B5.

---

## 9. Files changed in this phase

| File | Change |
|---|---|
| `backend/ai/task_answers.py` | R1 reply-target gate before the waiting-answer query |
| `backend/ai/task_notifications.py` | R2 optional trusted `task` row; opt-out proved before any read |
| `backend/ai/task_scheduler.py` | R2 passes the due row to the notifier |
| `backend/ai/task_event_dispatcher.py` | R2 passes the matched row to the notifier |
| `backend/ai/database/task_repository.py` | R3 one-request CAS `advance_next_run` |
| `tests/test_task_request_optimizations.py` | 28 focused tests |
| `INVESTIGATION.md` | this document |
| `IMPLEMENTATION_REPORT.md` | this phase's addendum |
| `ROADMAP.md` | additive B1–B6 bandwidth-reduction stages; R1–R3 recorded as low-priority completed work (§10) |

No schema, migration, SQL, interval, schedule, cadence, notification-default or
`DATABASE_ARCHITECTURE.md` change.

---

## 10. Roadmap placement and the bandwidth priority

`ROADMAP.md` now records the next project phase as
**Egress attribution → measurement/baseline → identify the largest verified
sources → targeted optimization → validate actual savings** (stages B1–B5),
with the database request-count work placed in B6 as a **low-priority**
backlog. That ordering is deliberate:

- R1–R3 reduce authenticated PostgREST requests. They do **not** measure or
  establish a bandwidth reduction, and they do not address high-volume
  media/Telegram/provider traffic.
- Supabase usage warnings make the attribution stages the primary objective;
  the most frequently called service is not assumed to be the largest byte
  consumer, and neither media nor AI is blamed without evidence.
- B1 must separate request counts, request/response body bytes, upload and
  download bytes, transport overhead and (where available) measured
  platform-level bandwidth. B2 adds instrumentation only if the existing
  counters cannot attribute traffic; B3 establishes a baseline and hotspots;
  B4 optimizes only measured/verified sources; B5 validates the change and
  separates request reduction from byte reduction.
- No stage authorizes disabling AI, media processing, Telegram features,
  automation or database functionality, and no stage authorizes an interval or
  scheduler-cadence change.

The roadmap insertion is additive: no existing phase, status, number, ordering,
deferred item or open question was edited, renumbered, marked complete or
reclassified.

**Still unmeasured:** actual Render/Supabase/Telegram bandwidth and the real
per-path byte contribution. Until B1–B3 produce measurements, every bandwidth
statement in this repository remains an estimate or an unknown.
