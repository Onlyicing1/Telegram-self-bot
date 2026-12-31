# Investigation — P0 Failed Occurrence Retry Query (2026-12-31)

## 1. Scope, baseline and evidence limits

Repository: `Onlyicing1/Telegram-self-bot`.

Task start state:

- Current worktree branch was `fix/conservative-model-testing` at
  `8fb6002ff0a3e134b983697db1eed92b7746773b`, with a clean working tree.
- `origin/main` was `275316c4be955311c25e931980fe7ed0308e4a16`
  (`perf: compact interaction companion and maintenance expiry storage`).
- The current branch was fast-forwarded to `275316c4` before any edit. No
  history was rewritten and existing stash entries were preserved.
- Local `main` remained at `90065e05a0b46f45570b5d079d1ab9d7b17ee6f8` in
  another chat's prunable worktree and was not touched.

No SQL was executed against Supabase. No index, schema change or migration was
applied. `DATABASE_ARCHITECTURE.md` was not changed because no database change
was approved.

Supplied database evidence (not rerun here):

```sql
SELECT *
FROM public.ai_task_occurrences
WHERE owner_id = 7283627550
  AND status = 'failed'
  AND retry_at <= now()
ORDER BY retry_at
LIMIT 10;
```

Observed plan for that query: Sequential Scan, approximately 16,314 rows
removed by the filter, 49 matching rows, approximately 3,177 shared buffer
hits, and approximately 110.939 ms execution time. The table previously held
approximately 16,362 rows.

This proves an inefficient plan for the tested SQL only. It does not prove
that this exact query caused all observed `ai_task_occurrences` GET requests.
The separate 24-hour REST sample (2,335 GET requests, 386 HTTP 406 responses,
3,507 PATCH requests) is not assumed to share one root cause.

## 2. Exact application query and call site

Application trace:

1. `backend/runtime/supervisor.py` constructs the single `TaskScheduler` with
   `get_task_repository()` and `self.owner_id` (the configured owner id,
   supplied as `7283627550` in the evidence).
2. `TaskScheduler.run_once` calls `_run_due_retries(reference)` on every wake.
3. `_run_due_retries` calls:

```python
due = await self.repository.list_due_retry_occurrences(
    self.owner_id, reference, MAX_RETRIES_PER_WAKE
)
```

`MAX_RETRIES_PER_WAKE = 10` in `backend/ai/task_scheduler.py`.

4. `SupabaseTaskRepository.list_due_retry_occurrences`
   (`backend/ai/database/task_repository.py`) builds one PostgREST read:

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

The egress label is `scheduler_wake`. `_serialize(now)` produces an ISO-8601
string from the timezone-aware reference datetime. The equivalent SQL is:

```sql
SELECT *
FROM public.ai_task_occurrences
WHERE owner_id = <owner_id>
  AND status = 'retry_pending'
  AND retry_at <= <reference>
ORDER BY retry_at
LIMIT <limit>;  -- scheduler passes 10
```

The in-memory fallback
(`InMemoryTaskRepository.list_due_retry_occurrences`) applies the same
predicate (`owner_id`, `status == "retry_pending"`, `retry_at <= reference`),
orders by `(retry_at, id)`, and applies `limit`.

No application query selects `status = 'failed'` with `retry_at <= now()`.
`failed` is a terminal occurrence state: `_ALLOWED_OCCURRENCE_TRANSITIONS`
allows only `failed -> failed`, and terminal failed rows are excluded from
scheduler retry discovery. Retries use the non-terminal `retry_pending` status,
and the schema constraint `ai_task_occurrences_retry_state` requires
`retry_at IS NOT NULL` for every `retry_pending` row.

## 3. Comparison with the previously tested SQL

| Clause | Tested SQL | Actual application query | Match |
|---|---|---|---|
| Table | `public.ai_task_occurrences` | `ai_task_occurrences` | Yes |
| Owner filter | `owner_id = 7283627550` | `owner_id = <scheduler owner_id>` | Yes, same equality shape; value comes from configured owner id |
| Status filter | `status = 'failed'` | `status = 'retry_pending'` | **No — different status value** |
| Due condition | `retry_at <= now()` | `retry_at <= <scheduler reference>` | Yes in shape; time is the application reference, not database `now()` |
| Ordering | `ORDER BY retry_at` (ascending) | `.order("retry_at")` (ascending) | Yes |
| Limit | `LIMIT 10` | scheduler passes `MAX_RETRIES_PER_WAKE = 10`; repository default is 10 | Yes |
| Selected columns | `*` | `select("*")` | Yes |

Conclusion: the previously tested SQL is **not** the application retry query.
It matches the query shape except for the status value. The tested `failed`
query is a terminal-row diagnostic, while the application actually polls
`retry_pending` rows. The absence of a usable index on owner/status/retry_at
affects both shapes, but the failed-row plan alone does not prove the
application retry query's production plan or request volume.

## 4. Existing schema, indexes and RLS

Relevant `ai_task_occurrences` columns: `owner_id bigint NOT NULL`,
`status text NOT NULL`, `retry_at timestamptz`, plus all other occurrence
fields selected by `SELECT *` and validated by `_occurrence_from_row`.

Existing indexes on `ai_task_occurrences` in the repository migrations and
canonical schema:

- Primary key `ai_task_occurrences_pkey (id)`.
- Unique `uq_ai_task_occurrences_task_key (task_id, occurrence_key)`.
- `idx_ai_task_occurrences_owner_scheduled (owner_id, scheduled_for DESC)`.
- `idx_ai_task_occurrences_task_scheduled (task_id, scheduled_for DESC)`.

No migration, canonical bootstrap, or `DATABASE_ARCHITECTURE.md` index
definition includes `status` or `retry_at`. `DATABASE_ARCHITECTURE.md` §16
currently says no `(status, retry_at)` index exists because the repository
does not issue that query; that sentence is stale relative to
`list_due_retry_occurrences` and remains untouched until an approved database
change updates the canonical schema document.

RLS and ownership:

- RLS is enabled on `ai_task_occurrences`.
- The existing policy is `anon_select_ai_task_occurrences FOR SELECT TO anon,
  authenticated USING (true)`, with `SELECT` granted to `anon` and
  `authenticated`.
- The backend DB client authenticates with `SUPABASE_SERVICE_ROLE_KEY`
  (service role), while every application occurrence query still explicitly
  filters `owner_id`. Writes also use the service-role client.
- An index does not change RLS or ownership checks. The proposed index keeps
  `owner_id` as its leading key and does not relax the explicit owner filter.

## 5. Why the tested plan is a Sequential Scan and index evaluation

With only `(id)`, `(task_id, occurrence_key)`, `(owner_id, scheduled_for)`,
and `(task_id, scheduled_for)` indexes, PostgreSQL has no index that provides
the `status` equality, the `retry_at` range/order, or the combined
`owner_id + status + retry_at` access path. The existing owner index can filter
by `owner_id`, but in this single-owner table that predicate is not selective
and it cannot supply `retry_at` ordering. Scanning approximately 16,362
heap rows and sorting/filtering is therefore the observed plan. The same
missing access path affects the actual `retry_pending` query.

The application query itself already expresses the required filter, ordering,
and bound. Changing selected columns would affect `_occurrence_from_row` and
execution/claim fields; no application-code inefficiency is confirmed, so no
application code was changed.

Index evaluation:

1. **Recommended: partial composite index on `(owner_id, retry_at)` with
   `WHERE status = 'retry_pending'`.**
   - `owner_id` equality leads the index.
   - `retry_at` supplies the range condition and ascending `ORDER BY` so the
     planner can stop after the `LIMIT 10` rows.
   - The partial predicate matches the fixed status filter and the schema
     CHECK guarantees non-null `retry_at` for those rows.
   - Only `retry_pending` rows are indexed; terminal `failed`, `succeeded`,
     `cancelled`, and `expired` history stays out of the index.
   - Storage is proportional to current retry-pending rows rather than all
     ~16k rows. Write maintenance occurs when a row enters or leaves
     `retry_pending` or its `retry_at` changes while in that status; terminal
     transitions do not add index entries.
2. **Alternative if plan-cache/generic-parameter matching is ever a problem:
   full composite `(owner_id, status, retry_at)`.**
   - It works for any status value and parameterized query, but indexes all
     occurrence rows, including terminal history, so it has larger storage and
     more write maintenance. It is not the smallest safe index.
3. **Do not index `status = 'failed'` as the application retry path.**
   Failed is terminal and the application never issues that retry query;
   indexing failed rows would add overhead without serving scheduler retries.

## 6. Exact proposed SQL and pending status

Proposed SQL (not applied; requires explicit approval):

```sql
CREATE INDEX IF NOT EXISTS idx_ai_task_occurrences_retry_due
    ON public.ai_task_occurrences (owner_id, retry_at)
    WHERE status = 'retry_pending';
```

After approval, the actual plan should be checked with a read-only query such
as:

```sql
EXPLAIN (ANALYZE, BUFFERS)
SELECT *
FROM public.ai_task_occurrences
WHERE owner_id = 7283627550
  AND status = 'retry_pending'
  AND retry_at <= now()
ORDER BY retry_at
LIMIT 10;
```

Expected result after the approved index is an Index Scan/Index Scan using the
partial index (with heap fetches for `SELECT *` and at most 10 rows). No such
plan has been run or verified here.

## 7. Safety boundaries, tests and remaining gaps

- No production Python code, state machine, claim CAS, transition, retry
  scheduling, ownership filter, duplicate-prevention unique index, recovery
  path, SQL migration, or `DATABASE_ARCHITECTURE.md` was changed.
- Added focused tests in `tests/test_task_occurrence_retry_query.py` for the
  real query shape (`status = 'retry_pending'`, no failed-row selection),
  owner/due/order/limit behavior, fallback semantics, read-only retry
  discovery, claim CAS preservation, and scheduler call-site limit 10.
- The query is **not claimed to be optimized in production** until the owner
  approves and applies the index and the actual plan is rechecked.
- Remaining verification gaps: exact production `retry_pending` row count and
  plan, production attribution of the 2,335 GET / 386 HTTP 406 / 3,507 PATCH
  sample, and canonical schema/report update after the approved database
  change.
