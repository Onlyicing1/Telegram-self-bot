# Implementation Report — AI provider fallback traffic (2026-12-13)

**Status:** IMPLEMENTED · TESTED OFFLINE · NOT LIVE VERIFIED.

No live provider, Telegram, Supabase or Render request was made from this
workspace, and Render was not deployed or restarted. The numbers below are
request COUNTS produced by the real `ProviderManager` with scripted provider
doubles. No byte or bandwidth figure is claimed.

## Root cause (verified in the source)

1. **Capability was declared per PROVIDER, routing happens per MODEL.**
   `ProviderManager._skip_reason` skips a provider only when
   `provider.capabilities.supports_tools` is false. Every provider adapter
   declares `supports_tools=True`, and `_candidate_models` adds every
   discovery-fed model id from the Test Modules pool. A tool-bearing request
   was therefore sent to models that reject tool calling.
   `_apply_failure` classified that rejection as `request` and returned
   WITHOUT recording anything — no cooldown, no unavailable mark, no memory.
   The same incompatible model received the same large request on EVERY
   subsequent request.
2. **A token-per-minute rejection was treated as a temporary window.**
   A provider 429 that proves `Requested` is above `Limit` (the observed
   Groq 19,868 vs 8,000) cooled the pair briefly or not at all, and the router
   then sent the IDENTICAL oversized request to the next model of the SAME
   provider. With a large discovery pool that is one large upload per model.
3. **Retired ids answered with 400/422 were not recognized.** The
   OpenAI-compatible classifier returned `request` for any 4xx other than
   401/403/404, so a provider that answers a retired model with 400 (rather
   than 404) was never marked unavailable.

## Implementation (3 files, no new router or authority)

- `backend/ai/providers/manager/health.py` — two pure evidence helpers:
  `is_tool_capability_rejection` (only real tool/function rejections; a
  contradictory `tool_choice` or an invalid parameter is not a missing
  capability) and `request_exceeds_rate_limit` (only the provider's own
  `Limit`/`Requested` numbers, only for token limits, only when
  `Requested > Limit`).
- `backend/ai/providers/manager/manager.py` — bounded per-pair memory
  `_tool_incompatible_models` (TTL 1 h, max 256 pairs), consulted ONLY for
  requests that need tools, so a model stays usable for plain chat;
  `_candidate_models(..., needs_tools=)` and `_model_unavailable(...)`
  honor it; `_remember_rejection_evidence` records what a failure proved.
  For a request larger than the provider's own token-per-minute limit it marks
  that pair unavailable AND blocks the remaining models of that provider for
  the current `chat()` call only (`request_exceeds_provider_limit` in the
  matrix). No provider-wide cooldown is created, so a later request still
  reaches its other models. HTTP 413 (context window) marks only the pair and
  keeps siblings eligible — the two limits stay separate categories.
- `backend/ai/providers/openai_compat.py` — a 400/422 whose own message names
  a missing/retired model now classifies as `model_not_found`, so the existing
  pair-unavailable rule applies instead of a silent repeat.

Retry, cooldown, quarantine, health ownership, provider order, fallback chain,
task #22, its schedule and every stored setting are unchanged. No provider was
removed and fallback is not disabled.

## Request counts (scripted provider doubles)

| Scenario | Before | After |
|---|---|---|
| Tool request, 5 pool models reject tools | 1 request to each, every call | 1 probe each, then **0** (skipped) |
| TPM 429 with `Requested > Limit`, 3 sibling models | 1 oversized upload **per model** | **1** per provider per call |
| TPM 429 with `Requested <= Limit` (window used up) | siblings tried | siblings tried (unchanged) |
| 413 context-window rejection | pair retried on every call | **0** after the first (pair marked) |
| Retired id answered with 400/422 | retried on every call | **0** after the first (pair marked) |
| Valid compatible fallback | served | served (unchanged) |
| Transient 5xx (retry + failover) | 1 retry, then failover | unchanged |

## Tests

New `tests/test_provider_fallback_traffic.py` (14 tests): tool-incompatible
model skipped on the next request and still usable without tools; an ordinary
400 does not blacklist a model; the capability memory is bounded; 400/422
retired-id classification; `Requested > Limit` stops same-provider fan-out and
is not repeated; an exhausted window still tries siblings; 413 marks one pair;
repeated rejections end in an honest failure with no further calls; compatible
fallback still serves; transient retry and cooldown unchanged.

Focused provider group: 155 passed (`provider_fallback_traffic`,
`dynamic_model_fallback`, `23_provider_mesh`, `ai_fallback_logging`,
`provider_tool_boundary`, `provider_structured_output`, `17_providers`,
`model_candidate_pool`).

## Remaining limitations

- The model list still comes from Test Modules results, which probe a simple
  completion. A model that answers plain chat but rejects tools can only be
  learned about from a real rejection; the first tool request of a process
  still reaches it once per pair.
- Token-per-minute evidence is read from the provider's error text
  (`Limit`/`Requested`). A provider that does not include those numbers keeps
  the previous cooldown/failover behaviour.
- No production measurement of outbound bytes exists here; only request counts
  from transport doubles were observed.

---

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
