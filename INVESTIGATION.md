# Investigation — Remaining P1 Bandwidth Optimizations (2027-01-01)

## 1. Scope, baseline and evidence limits

Repository: `Onlyicing1/Telegram-self-bot`, branch `main`.

Baseline at the start of this task: `main` and `origin/main` were both
`2a6dc6c` (includes P0-1 `275316c4be955311c25e931980fe7ed0308e4a16` and the
P0-2 partial index state). No history was rewritten; unrelated pre-existing
untracked test files were preserved.

Constraints followed: no SQL/schema/migration/RPC/production Supabase change,
no `DATABASE_ARCHITECTURE.md` edit, no Render configuration, environment
variable, secret or deployment change, and no second scheduler/executor/client
or configuration authority.

The 24-hour endpoint totals in the task request are observed endpoint-level
metrics, not caller attribution. Production request logs, Render destination
composition and Render outbound byte attribution were not available in this
workspace. Therefore this report separates:

- **source-proven mechanisms** (exact call sites and repository requests);
- **local test measurements** (fake clients/fixtures);
- **projections** (calculated from cadence/TTL, not production measurements).

No production bandwidth savings are claimed.

## 2. P1.1 — AI tasks / occurrences

### 2.1 Point-read 406 responses (implemented)

`SupabaseTaskRepository.get_task`, `get_occurrence` and `delete_task`'s read
used `.maybe_single().execute()`. PostgREST singular responses return HTTP 406
(PGRST116, "JSON object requested, multiple (or no) rows returned") when a
legitimate lookup finds no row. The repository already maps a list, a dict or
`None` via `_map_record` / row handling. All three now use `.limit(1)`.

- Effect: legitimate missing-row lookups receive a normal 200 empty list
  instead of a 406 error response. Request count is unchanged (one request).
- Scope limit: the observed 360 errors on `ai_task_occurrences` GET cannot all
  be attributed to this path from source alone; failed/other requests are not
  proven to be absent. The source-level 406 mechanism is removed for these
  three lookups.

### 2.2 Scheduler retry discovery polling (implemented)

`TaskScheduler.run_once` calls `_run_due_retries` on every wake and that always
issued `list_due_retry_occurrences` (`SELECT * ... status='retry_pending'
retry_at <= reference ORDER BY retry_at LIMIT 10`, label `scheduler_wake`).
Each idle wake therefore paid one full-row occurrence GET even when no retry
was pending.

Implemented:

- `TaskRepository.retry_hint_state` (default `(None, False)` = unknown).
- `InMemoryTaskRepository` returns earliest `retry_pending.retry_at`, known.
- `SupabaseTaskRepository` reads only `retry_at` with
  `status='retry_pending'`, ordered ascending, `limit(1)`, label
  `scheduler_wake`. Healthy durable results are cached per owner for 300 s;
  at most 32 owners. Failed/ambiguous reads return `(None, False)` and are
  never cached.
- Write-through invalidation on `create_occurrence`, `claim_occurrence`,
  `transition_occurrence`, `resume_waiting_for_answer`, `delete_task`,
  `list_due_retry_occurrences`, including fallback writes. A generation token
  cancels in-flight stale fills.
- `TaskScheduler._run_due_retries` skips the full due query only when the hint
  is known and is either `None` (no retry_pending row) or strictly in the
  future. A due hint, unknown repository, or failure still runs the
  authoritative query and existing claim CAS.

### 2.3 Waiting-answer empty reads (implemented)

`TaskAnswerResolver` calls `list_waiting_answer_occurrences` for owner replies.
When no occurrence is parked on `waiting_answer`, every reply repeated the GET.

Implemented: `SupabaseTaskRepository` caches only healthy durable empty results
for 300 s per owner (32-owner bound), invalidated write-through by occurrence
mutations/resume/delete via the shared generation token. Non-empty results are
never cached; failed reads are never cached and still degrade through the
existing path.

### 2.4 Outcome notifier on untrusted callers (implemented)

For retry outcomes the scheduler has no task row (`task=None`), so
`TaskOutcomeNotifier.notify_persisted` read the occurrence and then the task.
Most tasks do not opt into outcome notifications. The notifier now reads the
task first for an untrusted caller and proves `_enabled(task)` before reading
the occurrence. An opted-out/deleted task therefore ends after one task GET
instead of an occurrence GET plus a task GET. An eligible task still reads the
occurrence to confirm the persisted status before sending; trusted callers and
the foreign-row rule are unchanged.

### 2.5 Occurrence PATCH traffic (investigated, not changed)

Observed `ai_task_occurrences` PATCH 3,543. Source call sites are claim CAS
(`status` guard + owner/task/key filters), terminal transition CAS, and
per-action checkpoints. `task_execution.py` already skips per-action
`_persist_runs` for single-action chains; multi-action chains preserve crash
checkpoints. No write of unchanged occurrence values was proven in the
lifecycle code. Suppressing CAS writes or checkpoints would weaken duplicate
protection or crash recovery, so no PATCH reduction was made.

## 3. P1.2 — username_state PATCH (investigated, not changed)

Observed 1,437 PATCH requests (~200 KB). Source trace: `ProfileEngine.updater`
renders the `{time}` template every minute; when the rendered value changes,
`username_service` persists the state. Unchanged values are already
semantic-deduped, so the remaining PATCHes correspond to intentional visible
content changes (the time display). `get_username_state` is intentionally not
cached (pinned by `tests/test_bio_state_cache.py::test_username_state_is_not_cached`),
and no invalidation-safe cross-caller consolidation was proven. The minor
post-write reads in `username_service.do_on` were inspected; they are not a
large traffic source and changing them does not reduce PATCH payloads. Left
unchanged; production payloads to confirm unchanged-write frequency were not
available.

## 4. P1.3 — ai_config / panel_settings / credential pool

### 4.1 Startup STT/TTS config reuse (implemented)

`RuntimeSupervisor._provision_media_engines` called
`_apply_persisted_stt_settings()` and `_apply_persisted_tts_settings()`, each
of which called `config_store.get_config(owner_id)` for the same `ai_config`
row. It now reads the config once and passes the snapshot to both helpers.
The helpers still read themselves when called without a snapshot, and a failed
snapshot stays `None` so degraded-read behaviour is preserved. Other call
sites (initial engine apply, handlers, web endpoints, trigger cache) are
unchanged.

### 4.2 panel_settings GET 521 (investigated, not changed)

`refresh_policy_snapshot` already caches for 5 minutes and is read from the
heartbeat path. Reservation accounting requires the fail-closed precheck read
plus authoritative reserve/confirm read; `_record_policy_floor` reads, writes
and confirms. Removing any of these would weaken fail-closed authority or
change error ordering. No safe reduction proven.

### 4.3 rpc/api_credential_pool 1,564 (investigated, not changed / blocker)

Source callers are `stt_credential_pool.prepare()` (all registered STT
providers), `tts_credential_pool.prepare(targets)` (all implemented TTS
providers in canonical fallback order) from the settings-apply paths, and
`credential_service.refresh_provider` from credential-management actions.
`credential_source.load` intentionally performs an RPC each time (reloading is
the refresh mechanism; snapshots are process-local, bounded and marked stale
on credential failure). At startup the STT and TTS apply loops can request
overlapping providers (Gemini and Speechmatics) twice in the same boot
sequence, but sharing those loads without a refresh/invalidation contract
would risk serving a stale credential after a management update. No such
change was made. Exact production boot/reconnect/settings-change split is not
available from source, so the 1,564 total cannot be attributed to one caller.

### 4.4 ai_config GET 738 (investigated, not changed beyond 4.1)

Call sites include the 30-second trigger cache in `ai_unified._load_triggers`
(already reuses its snapshot), handlers, web endpoints and engine restore.
No duplicate read was proven safe to remove beyond the startup STT/TTS pair;
no cross-request config cache was added because runtime config updates require
proven invalidation and no new configuration authority is allowed.

## 5. P1.4 — bot_settings / AI tool history

### 5.1 Candidate pool repeated publication (implemented)

`candidate_pool.publish` rewrites the full candidate document on every
complete Test Modules run, including identical feeds. Observed `bot_settings`
POST 128 (~1.77 MB) is not assumed to be one key or one caller.

Implemented: a semantic signature of the built document excluding
`published_at` (includes `providers` and `tested_available`) is remembered
after a successful write together with the write function identity and a
monotonic timestamp. An identical feed is skipped while the last successful
publication is younger than `_REFRESH_AFTER_S = MAX_AGE_S - 3600` (23 h), and
is rewritten before the 24 h freshness boundary. Failed writes are never
remembered, so the next publish retries; any content change rewrites
immediately. This is process-local memory only and does not create a new
persistent authority.

Other inspected `bot_settings` writers (`test_snapshot.save_snapshot`,
`model_maintenance._persist_locked`, `_bot_settings_put_sync` known-value
skip/upsert) already perform semantic/known-value checks. P0-1 already removed
reconstructable companion text and maintenance expiry timestamps; those
documents were not re-changed. Exact attribution of the 1.77 MB across keys
needs production payload/key logs, which were not available.

### 5.2 ai_tool_history POST 796 (~237 KB) (investigated, not changed)

`ToolExecutor` schedules exactly one `record_tool_call` insert per executed
tool call after execution; no duplicate, unchanged-value or reconstructable
write was found. The endpoint is insert-only audit history, so reducing it
would drop audit records. Left unchanged.

## 6. P1.5 — Outbound attribution audit and gaps

Source review found backend `httpx` client/request instantiations
instrumented through `egress.async_client_kwargs` / `sync_client_kwargs` or
`request_category` (providers, discovery, model discovery, Exa, STT/TTS,
web_fetch, DB PostgREST transport, Render API, disabled diagnostic), ASGI
responses instrumented, and Telethon self/helper connection classes
instrumented. Telegram media upload/download call sites use
`egress.telegram_upload` / `record_telegram_download`.

Known source-level gaps:

- Supabase Storage `storage3` client calls (`appearance_service` list/download/
  remove, `anti_edit_delete` remove) bypass the httpx egress hooks; storage
  uploads are only manually `record_exact` in appearance/AED paths.
- MTProto framing, TLS, DNS, TCP retransmissions and kernel-buffered bytes are
  not measured by HTTP request counters.
- The historical Render measurement (~99.8% NAT) is not current evidence and
  its destination composition was never established. The
  `render_sources_diagnostic` remains disabled and was not enabled or changed.
- No production caller/payload log breakdown was available to attribute the
  observed endpoint totals to specific loops or restarts.

## 7. Local measurements and test evidence

All figures below are local fake-client/fixture measurements or projections,
not production measurements.

| Optimization | Local before | Local after | Test |
|---|---|---|---|
| Point reads (`get_task`/`get_occurrence`/`delete_task`) | 1 GET, 406 on missing via `maybe_single` | 1 GET, `limit(1)` accepted, 200 empty shape | `tests/test_p1_bandwidth_optimizations.py` |
| Idle scheduler wake (3 wake test) | 4 hint/retry GETs (3 retry + 1 next-run) | 2 hint/retry GETs (1 retry hint + 1 task hint) | `tests/test_task_next_run_hint_cache.py`, `test_p1_bandwidth_optimizations.py` |
| Idle retry discovery | 1 full occurrence GET per wake | 1 narrow `retry_at` GET per 300 s TTL (projection at 60 s wakes: 1,440 -> 288/day) | `test_p1_bandwidth_optimizations.py` |
| Empty waiting-answer lookup (2 replies) | 2 occurrence GETs | 1 occurrence GET | `test_p1_bandwidth_optimizations.py` |
| Untrusted opt-out outcome notification | 2 GETs (occurrence + task) | 1 task GET | `test_task_request_optimizations.py`, `test_p1_bandwidth_optimizations.py` |
| Identical candidate pool publish | 2 writes | 1 write; refresh/changed/failed paths exercised | `test_p1_bandwidth_optimizations.py`, `test_model_candidate_pool.py` |
| Startup persisted STT+TTS config reads | 2 `ai_config` GETs | 1 `ai_config` GET | `test_p1_bandwidth_optimizations.py` |

Invalidation, failure and concurrency-sensitive paths covered: retry hint
skip/query matrix (idle/future/due/unknown/failure), cache TTL and owner
isolation, write-through invalidation on create/claim/transition/resume/delete/
due list, generation cancellation of stale fills, waiting-answer empty vs
non-empty/failure/TTL/invalidation, candidate pool changed
`tested_available`/23 h refresh/failed write not cached, and supervisor failed
config fallback.
