# Implementation report — P0 Failed Occurrence Retry Query (2026-12-31)

## 1. Status, baseline and stage

**Completed stage:** source-verified investigation and focused regression tests
for the P0 Failed Occurrence Retry Query task, requested on 2026-12-31.

**Repository state at start:** `Onlyicing1/Telegram-self-bot`, worktree branch
`fix/conservative-model-testing` at
`8fb6002ff0a3e134b983697db1eed92b7746773b`, clean working tree. `origin/main`
was `275316c4be955311c25e931980fe7ed0308e4a16`
(`perf: compact interaction companion and maintenance expiry storage`). The
current branch was fast-forwarded to `275316c4` before editing; existing
history and stash entries were preserved. Local `main` remains at
`90065e05a0b46f45570b5d079d1ab9d7b17ee6f8` in another chat's prunable
worktree and was not touched.

**Result:** no application-code change was needed. The optimization is
exclusively a proposed database index, which remains unapplied pending
explicit owner approval. No SQL was executed against Supabase and no migration
was created or applied.

**Next stage:** obtain explicit approval, apply the proposed index in Supabase,
recheck the actual query plan with `EXPLAIN (ANALYZE, BUFFERS)`, update
`DATABASE_ARCHITECTURE.md` and migration records for the approved database
change, and measure production results. Commit/push verification is completed
at delivery and recorded in the final delivery report.

## 2. Verified root cause, query and call site

Full source trace is in `INVESTIGATION.md`. Summary:

- The scheduler call site is `TaskScheduler.run_once` →
  `_run_due_retries` → `SupabaseTaskRepository.list_due_retry_occurrences(
  self.owner_id, reference, MAX_RETRIES_PER_WAKE)` with
  `MAX_RETRIES_PER_WAKE = 10`.
- The actual PostgREST query is:

```python
self._client.table("ai_task_occurrences") \
    .select("*") \
    .eq("owner_id", owner_id) \
    .eq("status", "retry_pending") \
    .lte("retry_at", _serialize(now)) \
    .order("retry_at") \
    .limit(limit) \
    .execute()
```

- The equivalent SQL is:

```sql
SELECT *
FROM public.ai_task_occurrences
WHERE owner_id = <owner_id>
  AND status = 'retry_pending'
  AND retry_at <= <reference>
ORDER BY retry_at
LIMIT <limit>;
```

- The previously tested SQL used the same owner equality, `retry_at <=`
  comparison, `ORDER BY retry_at`, `LIMIT 10`, and `SELECT *`, but filtered
  `status = 'failed'`. The application never issues that failed-row retry
  query: `failed` is terminal; retries use `retry_pending`, with the schema
  CHECK requiring `retry_at IS NOT NULL`.
- The verified reason for the tested Sequential Scan is the absence of any
  index containing `status` and `retry_at` (or a matching partial predicate).
  Existing indexes cannot provide the status equality plus `retry_at`
  range/order access path. The tested plan does not by itself attribute all
  observed GET/406/PATCH traffic.

## 3. Exact files changed

| File | Change |
|---|---|
| `tests/test_task_occurrence_retry_query.py` | New focused tests for the actual Supabase query shape, `retry_pending` versus terminal `failed` exclusion, owner/due/ASC order/LIMIT behavior, fallback semantics, read-only retry discovery plus claim CAS preservation, and scheduler call-site limit `MAX_RETRIES_PER_WAKE = 10`. |
| `INVESTIGATION.md` | Replaced in full with the current P0 baseline, exact query/call-site trace, comparison to the supplied SQL, existing index/RLS findings, index evaluation, proposed SQL and remaining gaps. |
| `IMPLEMENTATION_REPORT.md` | Replaced in full with this actual implementation state. |

No production Python source file was changed. No SQL, migration, RLS policy,
`DATABASE_ARCHITECTURE.md`, or occurrence state transition was changed. The
unique duplicate-prevention index and all claim/transition/retry/recovery
semantics remain untouched.

## 4. Proposed database optimization and why it is safe

### 4.1 Exact proposed SQL — pending approval, not applied

```sql
CREATE INDEX IF NOT EXISTS idx_ai_task_occurrences_retry_due
    ON public.ai_task_occurrences (owner_id, retry_at)
    WHERE status = 'retry_pending';
```

### 4.2 Why existing indexes are insufficient

Existing indexes are the primary key `(id)`, unique
`(task_id, occurrence_key)`, `(owner_id, scheduled_for DESC)`, and
`(task_id, scheduled_for DESC)`. None contains `status` or `retry_at`.
`owner_id` is a single-owner column and is not selective; the owner-scheduled
index cannot provide the `status = 'retry_pending'` filter or ordered
`retry_at <=` access.

### 4.3 Why the partial index is the smallest safe choice

- `owner_id` equality is the leading key.
- `retry_at` is the range and ascending-order key, allowing the query to stop
  after the `LIMIT 10` rows.
- `status = 'retry_pending'` is a fixed query constant and matches the partial
  predicate; the existing `ai_task_occurrences_retry_state` CHECK guarantees
  those rows have non-null `retry_at`.
- Terminal `failed`/`succeeded`/`cancelled`/`expired` rows are excluded from
  index storage. Storage and write overhead apply only to retry-pending rows
  entering/leaving the partial index or changing `retry_at`; terminal history
  adds no entries.
- RLS and ownership behavior are unchanged: the index does not bypass RLS,
  does not change the explicit `owner_id` filter, and does not replace the
  unique duplicate-prevention index.
- A larger full composite `(owner_id, status, retry_at)` index is an
  alternative if parameterized plan-cache matching ever prevents partial-index
  use, but it indexes all ~16k rows and has higher storage/write cost.
- Indexing the tested terminal `status = 'failed'` query is not recommended:
  the application does not issue it as a retry path.

No application-code change was made because the query already expresses the
required filter/order/limit and all selected columns are consumed by the
existing occurrence mapping and execution contract.

## 5. Actual implementation results and unverified items

- Application query verified: `status = 'retry_pending'`, owner scoped,
  `retry_at <= reference`, ordered by `retry_at`, `LIMIT 10` at the scheduler
  call site, `SELECT *`.
- Database index proposal: pending explicit approval; **not applied**.
- Production plan after index: **not checked**; no claim that the query is
  optimized in production.
- Tests added: 4 focused tests covering the actual query builder shape and
  relevant repository semantics.
- No measured production request or byte reduction is claimed.

## 6. Checks run and results

All commands ran offline with the repository's existing dependencies.

- Focused task repository/scheduler/retry suites:
  `.venv/bin/python -m pytest -q tests/test_task_occurrence_retry_query.py tests/test_task_repository.py tests/test_task_scheduler.py tests/test_task_reliability_repair.py tests/test_task_durable_wait.py tests/test_task_durable_answer.py tests/test_task_scheduler_next_hint.py`
  → **161 passed, 1 warning in 3.94 s** (exit 0).
- Full suite: `.venv/bin/python -m pytest -q`
  → **9,141 passed, 27 skipped, 5 warnings in 196.43 s** (exit 0).
- `.venv/bin/python -m compileall -q backend tests` → pass (exit 0).
- `git diff --check` → pass (exit 0).

The preserved `AI_LATENCY_TRACE` documentation contract line below is kept
unchanged so the existing latency-report test continues to verify it.

## 7. Remaining actions and gaps

1. Owner must approve the exact `CREATE INDEX` SQL above.
2. After approval, apply it in Supabase (no deployment or migration was
   applied here) and recheck the actual `retry_pending` query plan with
   `EXPLAIN (ANALYZE, BUFFERS)`.
3. Update `DATABASE_ARCHITECTURE.md` and migration records only as part of
   the approved database change; the current §16 statement that no
   `(status, retry_at)` index exists because the repository does not issue
   that query is stale and was intentionally left unchanged here.
4. Production attribution of the 2,335 GET / 386 HTTP 406 / 3,507 PATCH
   sample remains unproven, and the production `retry_pending` row count and
   post-index plan are unknown until verified.
5. Local `main` parity is constrained by the existing prunable worktree in
   another chat; remote `main` and current worktree HEAD are verified at
   delivery.

## Appendix — preserved latency trace example (unchanged)

AI_LATENCY_TRACE id=9f3a1c7d2e40 outcome=success total_ms=1619.8 stage_count=11 dropped=0 skipped=0 provider=gemini model=gemini-2.5-flash provider_calls=2 provider_retries=0 tool_calls=0 db_calls=6 db_ms=48.2 stages=telegram_update:1.8:ok,semaphore_wait:0.3:ok,config_load:12.4:ok,telegram_context:41.6:ok(messages=10),ai_history_restore:26.7:ok(depth=1,count=50),context_build:1.2:ok(depth=1),prompt_build:8.9:ok(depth=1),provider_request:1498.3:ok(depth=1,attempt=1,call=primary),conversation_update:0.6:ok(depth=1),ai_engine:1536.9:ok,telegram_delivery:26.8:ok(chunks=1)
