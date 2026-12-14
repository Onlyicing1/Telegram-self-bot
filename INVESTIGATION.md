# INVESTIGATION — Task #22 Gemini model catalog mismatch

**Date:** 2026-12-11

**Scope:** forensic source investigation only. No production code, test,
database, Render or environment change was made. No provider request was made.
No external web research was used. The only file changed is this report.

**Subject:** Task #22 (`Update Bio`) stores:

```json
{
  "mode": "manual",
  "provider": "gemini",
  "model": "gemini-3.5-flash",
  "fallback": true,
  "fallback_scope": "same_provider",
  "fallbacks": []
}
```

The owner-wide configuration uses `gemini/gemini-3.5-flash-lite`.

Runtime logs from 2026-12-10 repeatedly showed:

```text
TASK_MODEL_ROUTING_UNAVAILABLE provider=gemini model=gemini-3.5-flash
Supabase due task query failed; using fallback:
'gemini/gemini-3.5-flash' is not an available model in the provider catalog
```

> **Post-fix status (2026-12-11, routing-reliability delivery).** This report
> records the PRE-FIX forensic findings. Conclusions 1, 2 and 4 below describe
> defects that are now corrected, and the original line numbers are
> historical:
>
> - Stored task and occurrence routing is validated **structurally**
>   (`normalize_routing(..., require_catalog=False)`), so a live-only model no
>   longer makes the task row unreadable.
> - Durable row mapping happens **outside** the transport `try`. A
>   mapping/validation error raises `TaskRepositoryMappingError` and is no
>   longer reported as a Supabase outage or replaced by the in-memory
>   fallback.
> - `TaskExecutionCoordinator._task_routing(occurrence, task)` validates the
>   occurrence snapshot (or the legacy task fallback) structurally, so
>   execution does not re-reject an immutable snapshot against a volatile
>   catalog.
> - Definition-time validation still consults the catalog and now reports an
>   unprovable pair as `catalog_unavailable`, distinct from
>   `invalid_model_routing` and `not_registered`.
>
> Sections 3.2 and 7.2 carry the corrected current behaviour inline.

---

## 1. Executive conclusion

The two log lines come from two different defects. They are not one catalog
exception propagating through one path.

1. **The task row cannot be read when the process-local discovery catalog does
   not contain `gemini-3.5-flash`.** `_task_from_row` re-validates the stored
   `model_routing` against `catalog_models`. That function uses a cached
   discovery list if one exists, otherwise the curated two-model Gemini list.
   The curated list contains only `gemini-2.5-flash` and `gemini-2.5-pro`. It
   does not contain either 3.5 model.
2. **The validation error is misreported as a Supabase failure.**
   `list_due_tasks` catches every exception from the row conversion in the same
   handler as transport failures. It logs `Supabase due task query failed`,
   marks the repository degraded, and queries the empty in-memory fallback.
   The Supabase query itself succeeded.
3. **`TASK_MODEL_ROUTING_UNAVAILABLE` is not produced by catalog validation.**
   It is produced only by `ProviderManager.chat` when `_routing_eligible`
   returns no eligible pair. Catalog rejection instead produces
   `invalid_task_routing` earlier. With an empty fallback list, a second
   preparation round excludes the already-attempted primary and produces this
   warning. A provider cooldown can produce it too. The log does not print the
   skip reason, so the exact runtime condition is not proven.
4. **The occurrence snapshot is present in source but cannot help this read
   failure.** The snapshot is copied once and is immutable. Execution still
   re-validates it against the volatile catalog, and the task row must be read
   before an occurrence can be created. No occurrence was created after the
   deployment, so the deployed snapshot behaviour was not exercised live.

The model itself is not proven invalid. The local catalog source and the
error-classification boundary are the proven defects.

---

## 2. Confirmed root cause

### 2.1 Confirmed: a stored manual route is validated on every task read

`backend/ai/database/task_repository.py`

- `_task_from_row` builds a `TaskRecord`, then calls `_validate_task_input`
  (`task_repository.py:569-574`).
- `_validate_task_input` reads `model_routing`. When the value is not `{}`, it
  calls `normalize_routing` and re-raises any `TaskModelRoutingError` as a
  `ValueError` (`task_repository.py:368-390`).
- `normalize_routing` calls `valid_pair` for the primary
  (`backend/ai/task_model_routing.py:201-254`).
- `valid_pair` checks exact membership in `catalog_models(provider)`
  (`task_model_routing.py:174-180`).

`catalog_models` (`task_model_routing.py:101-118`) is:

```text
cached = get_cached_models(provider)
items = cached if cached else fallback_models(provider)
return chat-capable ids
```

`get_cached_models` returns any cached entry, without checking its status, age
or credential fingerprint (`backend/ai/model_discovery.py:594-600`).
`fallback_models` returns the curated list. For Gemini that list is:

```python
"gemini": ["gemini-2.5-flash", "gemini-2.5-pro"]
```

(`model_discovery.py:121-124`).

`gemini-3.5-flash` and `gemini-3.5-flash-lite` are both absent from that list.
Therefore, on a fresh process with no successful discovery, a task row that
stores either model cannot be converted to a `TaskRecord`. This is
deterministic from source; it does not depend on Google's API.

The error text is exactly the one in the runtime log. The `gemini/` prefix is
added only for display:

```python
f"'{provider}/{model}' is not an available model in the provider catalog"
```

The stored model is `gemini-3.5-flash`; the log string
`gemini/gemini-3.5-flash` is not a prefixed model ID.

### 2.2 Confirmed: the due-task handler misclassifies that validation error

`SupabaseTaskRepository.list_due_tasks`
(`backend/ai/database/task_repository.py:1376-1379`):

```python
try:
    result = await self._run(... .execute(), label="scheduler_wake")
    self._mark_supabase_ok()
    return [_task_from_row(row) for row in (result.data or [])]
except Exception as exc:
    self._degrade("Supabase due task query failed; using fallback: %s", exc)
    return await self._fallback.list_due_tasks(owner_id, now, limit)
```

The Supabase call is inside the same `try` as `_task_from_row`. The call
succeeds; the row conversion raises `ValueError`; the handler logs a query
failure and calls the in-memory fallback. The in-memory repository has no
durable task rows, so it normally returns `[]`. The scheduler then sees no due
task and creates no occurrence.

The same structural problem exists in `get_task`, `list_tasks`,
`list_event_tasks`, `update_task` and `delete_task`: a definition-validation
error is handled as a store failure. In this case:

- `get_task` returns `None` after degrading, instead of returning the stored
  row or a validation error.
- `update_task` starts with `get_task`; a `None` result is reported as
  not found.
- `list_tasks` can return an empty or partial list.

This is why the user-visible symptom is not limited to the scheduler.

### 2.3 Confirmed: the repository is marked unavailable even though it answered

`_degrade` calls `_mark_fallback` with the original `ValueError`
(`task_repository.py:1106-1114`, `1169-1181`). `_classify_degradation` defaults
an unrecognised exception to `FALLBACK_REASON_UNAVAILABLE`
(`task_repository.py:226-241`). The repository therefore reports
`fallback_active=True` and `fallback_reason="unavailable"` after a successful
query. That state is visible to the task-management UI. It is a false outage
report.

### 2.4 Confirmed: a failed discovery caches the fallback list as the catalog

`fetch_models` (`backend/ai/model_discovery.py:342-430`):

- A complete API catalog with status `ok` is cached.
- On error, empty or incomplete pagination, it caches the fallback list with a
  non-`ok` status and `_last_source="fallback"`.
- `get_cached_models` returns that fallback list.
- `catalog_models` treats it as the authoritative catalog because it only asks
  whether the cache is non-empty.

So a failed refresh does not merely leave the previous catalog in place. It
**replaces** the catalog used for validation with the two-model offline list.
A refresh can downgrade a working execution catalog.

### 2.5 Confirmed: `TASK_MODEL_ROUTING_UNAVAILABLE` has a different origin

The warning is logged only at
`backend/ai/providers/manager/manager.py:265-289`, after
`_routing_eligible` returns an empty list.

`_routing_eligible` (`manager.py:1147-1204`) skips a pair when:

- the pair is in `attempted_candidates` for this execution;
- the provider is not registered;
- the provider is not healthy (including cooling down or quarantine);
- tools are required but the provider does not declare tool/function calling.

It does not check catalog membership. Catalog rejection in `chat()` returns
`invalid_task_routing`, not this warning (`manager.py:169-180`,
`1116-1138`).

The warning text says "configured model is unavailable; no fallback was allowed
or none was available". That text is not the reason. The reason is in the
response's `provider_matrix`, but the warning does not print it.

### 2.6 Confirmed: an empty fallback plus a second preparation round produces it

`AIActionPreparator.prepare` raises a `TaskPreparationError` when the manager
returns a failed response (`backend/ai/task_execution.py:395-410`).
`TaskExecutionCoordinator._prepare_calls` runs up to three rounds and shares
one `attempted_candidates` list across them
(`task_execution.py:2085-2170`).

The manager records the failed primary in `attempted_candidates` and returns it
in the response metadata. On the next round:

1. the primary is excluded as `attempted_in_this_execution`;
2. `fallbacks` is empty, so no second configured pair exists;
3. `_routing_eligible` returns an empty list;
4. the manager logs `TASK_MODEL_ROUTING_UNAVAILABLE`.

This is a correct "do not ask the same pair twice" decision, but it is reported
as "model unavailable". The response also sets `fallback_exhausted=True` even
though no fallback candidate existed and no fallback was attempted.

This is the strongest explanation for the repeated warning after a Gemini 429:
round 1 records the primary, rounds 2 and 3 cannot use it. It is a hypothesis
about the runtime sequence, not a proven fact, because the log excerpt does not
include the preceding `AI_PROVIDER_FAILURE` line or the provider matrix.

---

## 3. Exact call paths

### 3.1 Due-task read and the misleading log

```text
TaskScheduler._run_due_sweeps
  -> SupabaseTaskRepository.list_due_tasks
     -> Supabase query .select("*")... .execute()      # succeeds
     -> _task_from_row(row)
        -> _validate_task_input
           -> normalize_routing(task.model_routing)
              -> valid_pair("gemini", "gemini-3.5-flash")
                 -> catalog_models("gemini")
                    -> get_cached_models("gemini")
                       or fallback_models("gemini")
                    -> [] (3.5 not present)
                 -> False
              -> TaskModelRoutingError
           -> ValueError("'gemini/gemini-3.5-flash' is not ...")
     -> except Exception
        -> _degrade("Supabase due task query failed; using fallback: %s")
        -> _fallback.list_due_tasks(...)               # memory, normally []
  -> scheduler sees no due task
  -> no occurrence is created
```

Source: `backend/ai/task_scheduler.py:316-360`,
`backend/ai/database/task_repository.py:1376-1379`,
`backend/ai/database/task_repository.py:569-574`,
`backend/ai/task_model_routing.py:101-118`, `174-180`, `201-254`.

### 3.2 Manual route through execution

```text
ai_tasks.model_routing
  -> create_occurrence(..., task=task)
     -> copies task.model_routing into the occurrence row
        (task_repository.py:1512-1530 Supabase; 895-920 InMemory)
  -> TaskExecutionCoordinator._task_routing(occurrence, task)
     -> occurrence snapshot wins; legacy {} reads the task row
     -> normalize_routing(raw)                        # catalog check again
  -> AIActionPreparator.prepare(..., routing=...)
     -> ProviderManager.chat(routing=...)
        -> _task_routing(routing)                     # catalog check again
        -> _routing_eligible(...)                     # configured pairs only
        -> provider request
```

Source: `backend/ai/task_execution.py:2211-2236`,
`backend/ai/task_execution.py:308-380`,
`backend/ai/providers/manager/manager.py:169-180`, `1116-1204`.

The snapshot preserves the route value. It does not preserve the catalog
state. The PRE-FIX execution normalized the snapshot against the catalog again
and could reject it. The routing-reliability delivery now validates the
snapshot structurally (`require_catalog=False`) and attempts the stored pair;
consult the catalog at definition time only, where an unprovable pair is
reported as `catalog_unavailable` instead of `invalid_model_routing`.

### 3.3 UI selection and save

```text
Taskloom model page
  -> _ensure_model_catalog(provider)
     -> discover_catalog_models(provider)
        -> fetch_models(...)                         # network / cache
  -> _model_choices(provider)                        # UI snapshot
  -> set:model_name:<index>
     -> routing_problem(draft)
        -> normalize_routing(draft_routing(draft))
           -> valid_pair(...)                        # current process cache
```

Source: `backend/bot/handlers/taskloom.py:1585-1610`, `1780-1810`,
`backend/ai/task_wizard.py:330-356`.

The UI can display a model from its `_MODEL_CATALOGS` snapshot and then fail to
select it if `_model_cache` changed in between. Both are process memory. Their
lifecycles are not identical.

---

## 4. Catalog source and discovery lifecycle

### 4.1 Authoritative sources

There is no database table that serves as the validation catalog. For
validation, the model list has two local sources:

1. **Live discovery** from the provider's `/models` endpoint. Gemini uses
   `/v1beta/models` with `x-goog-api-key`, `pageSize=100`, and
   `nextPageToken` pagination (`backend/ai/model_discovery.py:524-599`).
2. **Curated offline list** `_FALLBACK_CATALOG` in
   `backend/ai/model_discovery.py:120-165`. It is the only static list.

Provider metadata (names, env vars, base URLs, default models) is in
`backend/ai/discovery.py::_PROVIDERS`. It does not contain a model catalog.

A third list exists for AUTOMATIC routing. `backend/ai/candidate_pool.py`
persists the last COMPLETE Test Modules feed as one `bot_settings` document,
and `RuntimeSupervisor._restore_ai_model_candidates` restores it into
`ProviderManager._model_candidates` at boot
(`backend/runtime/supervisor.py:291-314`). That list is freshness-checked and
bounded, but it is not read by `catalog_models` or `normalize_routing`, and it
does not populate `_model_cache`. A model can therefore be in the manager's
durable candidate pool and still be rejected by task-route validation.

### 4.2 Gemini discovery filtering

For each model returned by Gemini, discovery:

- strips the `models/` resource prefix;
- drops duplicate names;
- drops names matching `_EXCLUDE_SUBSTRINGS` (`embedding`, `image`, `audio`,
  `tts`, `search`, and others; `model_discovery.py:75-108`);
- keeps only models whose `supportedGenerationMethods` contains
  `generateContent`;
- keeps the input token limit as context length;
- sorts by name.

`gemini-3.5-flash` contains none of the excluded substrings. If the API returns
it with `generateContent`, discovery retains it. There is no name rule that
targets 3.5.

### 4.3 Pagination

- Up to 10 pages (`_MAX_DISCOVERY_PAGES = 10`).
- A later-page failure or a still-present token at the bound returns
  `incomplete`.
- `fetch_models` discards the partial set and publishes the curated list.
- It does **not** publish a truncated first page as the catalog.
- Therefore 3.5 cannot be hidden by a fixed first-page slice. It can be hidden
  only if the live API does not list it, or if the whole live fetch fails and
  the curated list replaces it.

### 4.4 Cache

- `_model_cache` is a process-local dict.
- `fetch_models` cache key includes a SHA-256 fingerprint of API key + base URL
  and a 600-second TTL (`MODEL_DISCOVERY_CACHE_TTL`).
- A cache hit is served only when the fingerprint matches and the TTL is open.
- A successful complete fetch stores the API list with `status="ok"`.
- A failed/empty/incomplete fetch stores the fallback list with the failure
  status.
- `get_cached_models` ignores all of that metadata. It returns the stored list.
- `clear_cache` exists but has no production call site. A process restart is
  the only routine way the cache becomes empty.

### 4.5 What refresh updates

A successful `fetch_models` replaces `_model_cache`, and `catalog_models` reads
that cache. So a successful refresh does update the catalog used by validation.

A failed refresh replaces it with the fallback list. That is the opposite of a
refresh. The Taskloom selector has its own `_MODEL_CATALOGS` snapshot with a
300-second healthy TTL and a 30-second failed TTL
(`backend/bot/handlers/taskloom.py:91-92`, `1585-1602`). Its 30-second retry is
not a forced fetch. `fetch_models` can still serve the cached fallback for the
full 600 seconds. Only the explicit Refresh callback uses
`refresh=True` / `force_refresh=True`.

### 4.6 Execution does not discover

The scheduler and `ProviderManager` never call `fetch_models` or
`discover_catalog_models`. They read the cache or the curated list. On a fresh
process, until the UI, Model Tester, or a catalog endpoint performs a
successful discovery, validation uses the two-model list. That is exactly the
state in which a stored 3.5 route fails.

No startup DISCOVERY is present in the inspected code. The boot restores a
persisted candidate pool into the manager, but it does not populate the
validation cache used by `catalog_models`.

---

## 5. Model-ID normalization findings

| Value | Where it comes from | How it is treated |
|---|---|---|
| `gemini-3.5-flash` | Stored in `ai_tasks.model_routing`; returned by Gemini discovery after stripping `models/` | Exact string membership; sent verbatim to the provider |
| `gemini/gemini-3.5-flash` | Only the `f"{provider}/{model}"` display string in the validation error | Not a stored ID; not a request ID; would fail membership if stored |
| `gemini-3.5-flash-lite` | Owner-wide `default_model` | Sent verbatim; never checked by `valid_pair` |

- No generic provider-prefix add/remove exists. The slash is display-only.
- Gemini discovery removes the `models/` resource prefix. The Gemini request
  adds `models/` back in the URL:
  `.../models/{model}:generateContent` (`backend/ai/providers/gemini.py:195-203`).
  A stored `models/...` value would produce a doubled prefix and would also
  fail membership. No inspected UI path stores that form.
- Membership is case-sensitive and exact. No alias map exists. A different
  suffix such as `-001` is a different ID.
- OpenRouter-style IDs legitimately contain `/`; the display prefix is
  ambiguous there, but the membership check uses the full raw ID. This does not
  affect Gemini.
- The UI can save a model that execution later rejects because the save check
  and the execution check use the same mutable cache at different times. The
  save is not a durable proof of catalog membership.

---

## 6. UI-versus-execution catalog comparison

| Aspect | Taskloom selector | ProviderManager execution |
|---|---|---|
| List for display | `_MODEL_CATALOGS` snapshot | None; manual route uses the configured pair |
| List for validation | `catalog_models` (`_model_cache` or fallback) | `normalize_routing` also uses `catalog_models` |
| List for automatic routing | Not used | `_model_candidates` (Model Tester + durable boot restore) |
| Refresh trigger | `_ensure_model_catalog` / Refresh callback | Never |
| Process restart | Empty; next open discovers or falls back | Empty; next validation uses fallback |
| ID representation | `ModelInfo.id`, unprefixed for Gemini | Same string, sent verbatim |

They share the same discovery function and the same ID representation. They do
not share a guaranteed snapshot:

- The selector's display snapshot can be newer or older than `_model_cache`.
- The manager's automatic candidate pool is separate from both.
- Manual routing bypasses the automatic candidate pool entirely.

The selector can show a model that `catalog_models` no longer accepts. The
reverse can also happen after a fallback list replaces a healthy cache: the
selector's older snapshot still shows 3.5, but selecting it fails.

The configured empty fallback is not a UI setting that changes this. It only
controls whether a second configured pair exists.

---

## 7. Task-specific routing and occurrence snapshot

### 7.1 What is correct

- `TaskRecord.model_routing` is part of the stored definition
  (`task_repository.py:491`).
- `OccurrenceRecord.model_routing` exists (`task_repository.py:494-495`).
- Both `create_occurrence` implementations copy the task's route at creation
  when the caller does not supply one (`task_repository.py:895-920`,
  `1512-1530`). The scheduler passes `task=task`
  (`backend/ai/task_scheduler.py:353`).
- The occurrence field is immutable: `model_routing` is in the immutable set
  for transitions (`task_repository.py:968`, `1633`).
- `_task_routing(occurrence, task)` prefers a non-empty snapshot. A legacy `{}`
  row reads the task row without writing it back
  (`backend/ai/task_execution.py:2211-2236`).
- The snapshot is the exact normalized route dict. It is not recomputed from a
  later task edit.

### 7.2 Why the PRE-FIX design did not prevent this failure

- PRE-FIX, a new occurrence could only be created after the task row was read,
  and that read re-validated the route against the catalog. The row read
  failed first, so the snapshot copy was never reached while the catalog was
  degraded.
- PRE-FIX, execution normalized the snapshot again, so a catalog that later
  lacked `gemini-3.5-flash` rejected the immutable snapshot at
  `stage="routing"` with `category="invalid_model_routing"`.
- **Corrected:** row reads and execution now validate the stored route by
  structure only, and execution attempts the configured pair. A legacy `{}`
  occurrence reads the task row without writing it back. The snapshot is
  therefore enough to keep a live-only model runnable through a degraded
  catalog; saving a NEW definition still requires an authoritative catalog or
  reports `catalog_unavailable`.

### 7.3 Deployment status

The source at HEAD contains the snapshot copy. This report does not claim that
the deployed build contains it, and it does not claim that any occurrence used
it. The owner's evidence says no Task #22 occurrence was created after the
latest deployment. The source explains a blocking read failure that would
prevent that creation; the deployment contents were not inspected.

---

## 8. Empty-fallback behavior

The configuration is valid: `fallback=true` with `fallbacks=[]` is accepted by
`normalize_routing`. `routing_pairs` returns only the primary pair
(`backend/ai/task_model_routing.py:301-312`).

| Configuration | Constructed pairs | Manager behavior |
|---|---|---|
| Fallback off | Primary only | `routing_pairs` returns the primary; non-empty fallbacks are refused at normalization |
| Fallback on, empty list | Primary only | Primary is attempted if eligible; on failure `_fallback` returns an honest terminal failure; no other provider/model |
| Fallback on, same-provider list | Primary + same-provider entries, configured order | Only same-provider pairs are eligible; order preserved; duplicates removed |
| Fallback on, cross-provider list | Primary + all configured entries, configured order | Configured order preserved; no unconfigured provider/model is added |

`_fallback` is terminal. It does not invoke a provider
(`manager.py:1650-1718`). So an empty list does not cause an unconfigured
fallback attempt. It also does not cause a "fallback execution failure":
there is no fallback execution.

The defect is the reporting, not the pair construction:

- If the primary is eligible and fails, the manager returns a terminal
  `fallback_exhausted=True` failure. With an empty list, that flag says
  "exhausted" even though no alternate existed.
- If the primary is not eligible, the manager returns
  `task_model_unavailable` with `fallback_exhausted=True` before any attempt.
- The warning says "configured model is unavailable" for a cooldown, an
  unregistered provider, a tool-capability skip and an already-attempted pair.
- The preparator converts the response to a generic `provider_failure`; the
  response's `reason` and `provider_matrix` are not carried into the
  occurrence diagnostics (`task_execution.py:395-410`).

If the warning came from the second preparation round, the correct
owner-facing statement is: "the configured primary was already attempted in
this execution and no fallback is configured." The current log does not say
that.

---

## 9. Exact origin of the misleading error classification

### 9.1 Confirmed origin

`SupabaseTaskRepository.list_due_tasks`
(`backend/ai/database/task_repository.py:1376-1379`) catches the
`ValueError` from `_task_from_row` and calls:

```python
self._degrade("Supabase due task query failed; using fallback: %s", exc)
```

The Supabase query did not fail. The failure is in local definition
validation, after the response. The log hides the stage.

`_degrade` then:

- classifies the `ValueError` as `unavailable` (not a transport category);
- sets `fallback_active=True`;
- logs at warning level;
- the caller queries `self._fallback.list_due_tasks`.

The fallback query is not affected by the same exception because it is an
in-memory repository. It also has no durable Task #22 row, so it returns `[]`.
The scheduler cannot distinguish "no due tasks" from "the one due task could
not be validated".

### 9.2 Other affected boundaries

The same broad `except Exception` pattern exists in:

- `get_task` (`task_repository.py:1360-1368`);
- `list_tasks` (`task_repository.py:1369-1373`);
- `list_event_tasks` (`task_repository.py:1399-1411`);
- `update_task` (`task_repository.py:1412-1440`);
- `delete_task` (`task_repository.py:1450-1500`);
- occurrence reads use a different validator and are not affected by the
  task-routing check.

A catalog validation error on any of these paths is reported as a store
failure. This can make Task #22 disappear from the list, appear "not found" on
edit, or fail to advance. Those are code consequences; the supplied runtime
evidence does not show which of them occurred.

### 9.3 `TASK_MODEL_ROUTING_UNAVAILABLE` is not the catalog exception

The warning at `manager.py:265-289` is emitted only after `_routing_eligible`
returns `[]`. The catalog exception is raised earlier by `normalize_routing`,
in the repository read or in `_task_routing`. It cannot reach this warning
because `chat()` returns `invalid_task_routing` for a normalization failure.

The exact skip reason is in the response metadata's `provider_matrix`. The
warning does not print it, and the preparator does not persist it. Therefore
the log cannot distinguish:

- `attempted_in_this_execution` (empty fallback, second round);
- `state=cooling_down` / quarantine / disabled;
- `not_registered`;
- `unhealthy`;
- `capability=no_tool_calls`.

The 429 evidence and the three-round preparation loop make
`attempted_in_this_execution` the strongest hypothesis. It is not proven
without the matrix or the preceding provider-failure line.

---

## 10. Existing test coverage and gaps

### 10.1 Coverage that exists

| Test file | What it proves |
|---|---|
| `tests/test_gemini_model_discovery.py` | Pagination with reserved tokens, 10-page bound, API failure falls back, no-generateContent falls back, key change refreshes |
| `tests/test_task_model_routing.py` | Gemini pages publish every eligible model, partial pages are discarded, unfinished pagination is incomplete, manager tries configured pairs and excludes attempts |
| `tests/test_taskloom_model_selector_catalog.py` | Selector loads the complete catalog, a failed refresh is reported, a successful refresh replaces a stale catalog, 3.5 appears in a refresh fixture, selector and router share the catalog |
| `tests/test_taskloom_model_routing.py` | Contract, manual persistence, editor round-trip, fallback order, same/cross-provider scope |
| `tests/test_task_routing_snapshot.py` | Snapshot copy, retry/resume immutability, legacy `{}` fallback, snapshot wins after task edit, empty fallback, already-attempted exclusion, non-idempotent send |
| `tests/test_task_request_optimizations.py` | Due-query transport failure degrades to the fallback |
| `tests/test_model_candidate_pool.py` | The durable Test Modules candidate pool is bounded, freshness-checked, published only from a complete feed, and restored into the manager |
| `tests/test_task_fallback_classification.py` | Transport/local/restricted degradation reasons |

### 10.2 Gaps that matter

1. No test stores a model that exists only in live discovery (for example
   `gemini-3.5-flash`), then simulates a failed refresh or empty cache and reads
   the task.
2. No test asserts that a stored manual route remains readable when
   `_model_cache` is empty or contains the fallback list. The routing tests use
   fallback-catalog models, so they pass without exercising this case.
3. No test asserts that `catalog_models` ignores a cached fallback/error/
   incomplete entry. The current code does not ignore it.
4. No test drives `list_due_tasks` with a manual-route row and a degraded
   catalog. A transport-failure test does not cover a post-query validation
   error.
5. No test asserts that a definition-validation error is not logged as
   "Supabase ... failed" and does not set `fallback_active`.
6. No test checks the `TASK_MODEL_ROUTING_UNAVAILABLE` reason or the
   `provider_matrix` persistence. The snapshot test covers the manager
   exclusion itself, not the warning or the lost diagnostics.
7. No test covers an empty fallback after the primary was already attempted in
   a preparation round, including the `fallback_exhausted=True` wording.
8. No test covers `models/`-prefixed, provider-prefixed, case-varied or alias
   model IDs.
9. No test covers the UI saving a model and execution later rejecting it after
   the process cache changes or restarts.
10. No test asserts that the durable boot-restored candidate pool and the
    validation catalog agree, or that a route can be validated when the pool
    contains it but `_model_cache` is empty.

### 10.3 Coverage that is explicitly not proof

`tests/test_task_routing_snapshot.py` monkeypatches
`backend.ai.task_model_routing.valid_pair` to `True`
(`tests/test_task_routing_snapshot.py:81`). It proves the snapshot lifecycle,
not catalog behavior. It cannot catch this defect.

`tests/test_task_model_routing.py` uses `gpt-4o-mini`, `gpt-4o` and
`gemini-2.5-flash`, all present in the curated lists. It proves routing order,
not live-only model retention.

---

## 11. Minimal implementation points for the next phase

These are requirements, not an implemented fix.

1. **Decouple task reads from the live catalog.** A stored route must not make
   the task row unreadable. Validate structure on read; validate catalog
   membership when the owner selects or saves a route, and define a separate
   execution policy for a stored route that is no longer in the current
   catalog.
2. **Make catalog membership status-aware.** Only a complete, current,
   correctly fingerprinted API catalog should be authoritative. A cached
   fallback/error/incomplete list must not be used to reject a stored model.
   Do not store the fallback list as if it were the provider catalog.
3. **Separate validation from transport in the repository.** A successful
   query whose row fails definition validation must not enter the Supabase
   degraded path, must not log a query failure, and must not query the memory
   fallback.
4. **Keep the execution error precise.** Distinguish
   `invalid_model_routing`, `catalog_unavailable`, `not_registered`,
   `cooling_down`, `attempted_in_this_execution` and
   `no_remaining_configured_candidate`. Do not label all of them
   `task_model_unavailable`.
5. **Preserve the routing evidence.** Log and persist the response
   `provider_matrix` reason, the configured pair and the actual attempts.
   Carry the response reason into `TaskPreparationError` diagnostics instead of
   collapsing it to `provider_failure`.
6. **Define the relationship between the validation catalog and the durable
   candidate pool.** The boot pool is proof of tested models, not a complete
   provider catalog. Do not silently use it as one, but do not reject a route
   that it proves while the ephemeral discovery cache is empty.
7. **Fix empty-fallback semantics in the message.** With `fallbacks=[]`, there
   is no fallback execution. Report "no fallback configured" or "primary
   already attempted; no fallback configured", not `fallback_exhausted`.
8. **Keep the snapshot immutable.** Do not re-derive it from the task row. If
   execution revalidates it, the policy must be deterministic and must not
   depend on a transient process cache.
9. **Add focused regression tests** for the gaps in section 10.2, especially
   the live-only model, the degraded catalog read, the due-task classification,
   the manager skip reason, and the empty-fallback second round.

A startup discovery call is an option, but it would make the scheduler depend
on a network request. It is not required if stored routes stop depending on the
live catalog.

---

## 12. Explicitly unverified runtime behaviour

- The exact catalog list at the moment of the failure is not in the supplied
  logs. It could be the curated fallback list, or an API catalog that did not
  include 3.5 for this key/API version. The validation error does not record
  the source or status.
- The exact skip reason for `TASK_MODEL_ROUTING_UNAVAILABLE` is not in the
  supplied logs. The warning omits the `provider_matrix`. The
  already-attempted explanation is the strongest hypothesis; provider cooldown
  is also possible.
- The Gemini `/v1beta/models` response for this API key was not inspected. The
  code would retain `gemini-3.5-flash` if the response contains it with
  `generateContent`; whether the response contains it is a runtime fact, not a
  source fact.
- The deployed build's exact commit is not inspected. Source at HEAD contains
  the occurrence snapshot; this report does not claim the deployed build ran
  it or that any occurrence exercised it.
- Whether the deployed boot restored a candidate pool that contains
  `gemini-3.5-flash` is not inspected. The pool would help automatic routing,
  but it is not read by the task-route validation path.
- No Task #22 occurrence was triggered, claimed or read by this investigation.
  The claim that no post-deployment occurrence exists is the owner's evidence.
- No live Supabase row, provider request, Render setting or environment
  variable was accessed or changed.
- Whether an existing occurrence ever ran as a static task because
  `get_task` returned `None` is not proven. The source permits that path:
  `execute` derives `instruction` from `task`; a `None` task makes
  `generation_authorized=False` and the stored action snapshot proceeds
  (`task_execution.py:843`, `910-914`). This is a code risk, not an observed
  event.

---

## Status summary

| Item | Status |
|---|---|
| Google model `gemini-3.5-flash` invalid | **Not established.** External verification says it is valid. |
| Curated fallback list lacks 3.5 | **Confirmed from source.** |
| Stored route revalidated on every task read | **Confirmed from source.** |
| Due-task log misclassifies validation as Supabase failure | **Confirmed from source and the log text.** |
| Failed discovery caches the fallback as the catalog | **Confirmed from source.** |
| `catalog_models` ignores cache status/TTL/fingerprint | **Confirmed from source.** |
| Snapshot copied and immutable | **Confirmed from source.** |
| Snapshot prevents this failure | **No.** The task read fails before creation, and execution revalidates. |
| `TASK_MODEL_ROUTING_UNAVAILABLE` from catalog validation | **No.** It is the manager's empty-eligibility path. |
| Exact runtime skip reason | **Unproven.** The log omits the matrix. |
| Task #22 live recovery | **Not claimed and not verified.** |

---

## 13. Reconciliation of the two pending changes (2026-12-14)

Two local commits were prepared before `origin/main` moved from `7ad2476` to
`0991c8c`. They were not pushed: remote main did not contain them. Both were
replayed onto `0991c8c`.

| Change | Status after reconciliation | Why |
|---|---|---|
| `e53e60e` — fill the Telegram context window with eligible messages | Kept, ported unchanged | The remote main does not page the surround window at all; it still reads exactly 10 raw rows and filters afterwards |
| `4722c31` — AI request latency trace | Kept, three conflicts resolved | The remote main rewrote the conversation stage and `run_sync_db`; the trace wraps the NEW code |

What changed upstream and mattered:

- `0991c8c` scopes history and reply resolution per chat and adds a reply chain
  of up to 15 messages. Its handler now excludes the replied-to message, its
  parent and every chain ancestor from the surround window, so the starvation
  the context fix addresses became more likely, not less.
- `0991c8c` changed `Dispatcher` stage 1 (chat-scoped `get_session`,
  `restore_history`, `add_user_message`) and the stage-5 assistant write. The
  latency commit's spans on those two calls conflicted. Resolution keeps the
  chat-scoped arguments inside the span, and the span's `count` metadata comes
  from `restore_history`'s returned row count.
- `7f8aa65` / `28d9128` added the egress-restriction handling inside
  `run_sync_db`. The latency commit had replaced that `try/except` with its own
  `failed` flag. Resolution keeps the restriction observation, the
  `CancelledError` re-raise and the `failed` attribution in one block; a
  cancelled round trip is attributed to the request but not counted as a failed
  database call.
- `30fb478` (Telethon traffic instrumentation) is unrelated: it counts socket
  bytes per 300 s. It does not measure request latency and did not overlap.

Not verified: no live Telegram, provider or database request was made. All
results come from the local test suite and source review.

---

## 14. Scheduled-message exclusion on the batched reaction engine (2026-12-14)

Intelligent Reaction must never evaluate a Telegram message that a claimed
scheduled Taskloom occurrence emitted. The exclusion now exists on the current
`origin/main` (`19abd0f`) architecture; it was ported from the backed-up local
state commit `7a1f320` (`refs/backups/2026-12-14/primary-worktree`, not part of
this history).

**Trusted identity, not a pattern.** `backend/services/scheduled_message_origin.py`
keeps a process-local, bounded (`MAX_ENTRIES = 512`), expiring (`TTL_S = 1800`)
map of the exact `(chat_id, message_id)` pairs that this process sent for a
claimed occurrence. `note_scheduled_send(sent)` records a pair only when the
send returned a usable identity. `is_scheduled_message(chat_id, msg_id)` is
read-only and idempotent. Text, destination alone, cadence and wording are
never consulted, so a manual message with identical text or in the same chat
has a different id and stays eligible.

**Trusted marker only.** The marker `SCHEDULED_OCCURRENCE_EXTRA` is written by
`TaskExecutionCoordinator` from runtime state into `ToolContext.extra`
(`backend/ai/task_execution.py`). It never comes from model output or a task
argument. The recording callers on the current tree are:

| Caller | Message it records |
|---|---|
| `SendMessageTool` (`backend/ai/tools/message.py`) | a scheduled `send_message` action |
| `AskOwnerTool` (`backend/ai/tools/question.py`) | a scheduled question |
| `TaskExecutionCoordinator._deliver_result` (`backend/ai/task_execution.py`) | an opted-in result delivery |
| `RuntimeSupervisor._notify_sender` (`backend/runtime/supervisor.py`) | an outcome notification |

**Gate placement.** `intelligent_reaction_service.process_outgoing_message`
checks the registry after the owner and inline-origin checks and BEFORE the
dedup registry, pending-input state, settings, probability draw, catalog read,
provider resolution, coalescing queue and AI request. A scheduled message
therefore costs no Intelligent Reaction resource and can never enter a batch.
It returns the stable status `skipped_scheduled_task`.

**Not ported — the old timing feature.** The backed-up engine also measured
per-message stages (`_EvaluationTimer`, `_log_timing`, catalog cache stats) and
lazily loaded replied text through `reply_loader`. The current engine evaluates
several independent messages in ONE provider request and ONE catalog read, so a
shared stage has no per-message duration; inventing an allocation would report
numbers the system did not measure. `reply_loader` was an optimisation of the
old single-message flow and does not map onto the batch contract. Both stay in
the backup, unported. The batch engine itself is unchanged.

**Verified offline.** 11 focused tests pass in
`tests/test_intelligent_reaction_scheduled_exclusion.py`; the existing
reaction/task suites pass (171); the full suite reports 8537 passed, 27 skipped,
0 failed. `py_compile` and `git diff --check` exit 0. No live Telegram, provider
or database request was made.
