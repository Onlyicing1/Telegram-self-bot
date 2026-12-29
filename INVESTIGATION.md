# Investigation — Supabase outbound-bandwidth hotspots (2026-12-28)

## 1. Scope, evidence baseline and canonical state

This investigation started from repository `main` at
`e4a03e09dd0d90a058788e525ecd08ce40dbb039`. Three pre-existing unstaged
Appearance edits (`backend/services/appearance_service.py`,
`backend/helper/inline_engine.py`, `backend/helper/panels.py`) were present and
preserved; they are not part of this task and are not staged in its commit.

The production figures below were **supplied with the task**. No Render,
Supabase, live-log or production-metric access was used, and no live write or
deployment was performed. They are logged HTTP body sizes for approximately
2026-12-27 22:34 UTC to 2026-12-28 22:34 UTC, not wire-level captures:

- `bot_settings` PATCH: 1,943 requests, 92,330,415 request-body bytes
  (~92.33 MB), average ~47.5 KB; 1,461 bodies ~42–74 KB and 482 bodies ~318 B.
- Other high-frequency endpoints: 5,606 `POST /rpc/api_credential_pool`,
  5,240 `GET /ai_tasks`, 3,548 `PATCH /ai_task_occurrences`, 2,721
  `GET /bot_settings`, 1,977 `GET /ai_task_occurrences`, 1,796
  `GET /panel_settings`, 1,459 `GET /bio_state`, 1,443
  `GET /username_state`.
- Overall logged traffic: 32,155 requests, 107,345,051 request-body bytes and
  33,197,208 response-body bytes.

The canonical reports recorded the low-priority database request work as B6
(R1–R3 and the 2026-12-02 recurring hot-path follow-up, plus the event-task
negative cache and Supabase quota-restriction breaker). This task is the next
targeted Supabase traffic investigation on top of that state. No existing stage
was skipped, and no schema, migration, `DATABASE_ARCHITECTURE.md`, scheduler
count or polling cadence was changed.

## 2. Priority A — why `bot_settings` PATCH carries large bodies

### 2.1 Call path and document model

`backend/ai/chat_interaction.py` stores every AI interaction request in one
`bot_settings` row, key `ai_chat_interaction_requests:v1`. The whole document
is a JSON object with up to 100 request records
(`MAX_STORED_REQUESTS`). Every `register_request`, `update_request`, and
delivery/lifecycle transition under the module lock serializes that entire
document and calls `db_client.settings_document_write`, which reaches
`backend/db/client.py::_bot_settings_put_sync` and issues a PostgREST PATCH or
INSERT against `bot_settings`.

There is no partial update of one request inside the JSON value: a write always
sends the full current document string. Because the supplied PATCH average is
~47.5 KB and 1,461 bodies are ~42–74 KB, the large traffic is therefore
explained by the size of that full document combined with the number of
lifecycle writes per request, not by a single settings-object update for
unrelated settings.

### 2.2 The duplicated payload fields

Before this change, each stored record serialized redundant copies of the same
large user-visible text:

- `display_prompt` duplicated `prompt` when both were identical.
- `response_text` duplicated the concatenated `rendered_chunks` for Replace
  results.
- `rendered_chunks` duplicated `[companion_text]` for Edit-mode companion
  results.

A real response can be tens of kilobytes (the UI's Replace answer and the
stored response are bounded separately from the 4 KB prompt). Every later
lifecycle write re-sent all of those duplicate bytes again. A single
interaction also performs several full-document writes:

- Replace: register, Helper/placeholder sent, running, delivering and completed
  updates (plus delivery/failure transitions as applicable).
- Edit attach: `attach_edit_interaction` previously called
  `register_request` (full write), then `update_request(... edit_ready ...
  response_text ...)` (a second full write carrying the large answer), then
  `completed` after the Helper send (a third full write).

The Edit attach path alone therefore sent the large answer-bearing document
more than necessary, and subsequent status updates kept re-sending the
duplicate aliases for every retained request in the document.

### 2.3 Small PATCH bodies and exact limits of attribution

The same table also holds independent small documents with separate keys
(`ai_chat_interaction_mode:v1`, `ai_content_language:v1`,
`ai_automatic_fallback:v1`, `ai_model_maintenance:v1`,
`optional_traffic_controls`, candidate-pool and Anti-Edit documents). Their
values are small and do not contain the interaction list. A short interaction
record/update also produces a small body. The supplied logs do not carry the
`bot_settings.key` or response body for each PATCH, so the exact split of the
482 ~318 B requests between these small documents and small interaction states
cannot be proven from source alone. What is proven is that they cannot be
explained by resending the 42–74 KB interaction document.

### 2.4 Concurrency and persistence properties

The document service keeps a process-local lock/cache and serializes read-modify-
write transitions before writing; this is unchanged. `_bot_settings_put_sync`
previously did a `SELECT key` followed by `UPDATE` or `INSERT`. That extra read
was visible as part of the high `GET /bot_settings` count and left a
row-existence race between the two HTTP requests. The new atomic
`.upsert(..., on_conflict="key")` keeps one request for both the insert and
update cases while preserving synchronous durable-write semantics. A fake
client without `upsert` still follows the original select-then-insert/update
fallback, so existing test doubles and error paths remain compatible. No
partial-document cache or distributed lock was introduced.

## 3. Priority B — other high-frequency endpoints

### 3.1 `POST /rpc/api_credential_pool` — 5,606 requests (unchanged)

Source inspection finds the RPC at exactly one boundary:
`backend/ai/credential_source.py::_vault_rows_sync` calls
`db.rpc("api_credential_pool", ...)`. Its callers are the STT/TTS credential
pools' `prepare()` calls from startup/settings-apply paths and credential
management, plus explicit credential-management refresh paths. No per-message,
per-media-request or polling call site was found. `credential_source.load()`
also returns the environment credential and falls back without raising when
the RPC is missing or fails.

The supplied 5,606 count therefore cannot be fully attributed to a proven source
call pattern from this tree; repeated settings-apply/credential-management
invocations or runtime deployment behavior not visible in source could account
for it. Changing or caching this path without that evidence would risk stale
credentials or change the documented pool refresh/fallback contract, so it was
left unchanged. Regression coverage confirms one lookup and correct fallback on
failure.

### 3.2 `GET /ai_tasks` — 5,240 requests (partially optimized)

`TaskScheduler.run_once` always processes due retries, then reads the advisory
`next_run_hint` and previously always ran `list_due_tasks` as well. For a future
boundary or an empty active-task set, that due query was redundant but the
scheduler could not distinguish “known no active task” from “hint read failed”.
`SupabaseTaskRepository.next_run_hint_state()` now returns `(None, True)` for a
successful empty result, `(None, False)` on read failure, and the existing
`next_run_hint()` remains advisory and never degrades the repository.

The scheduler skips the due sweep only when the task hint is known and either
empty or in the future. A failed/unknown hint still runs the due sweep, retries
are never skipped, and due boundaries execute and refresh as before. The
source-derived idle/future wake cost falls from three repository reads
(retries + hint + due) to two (retries + hint). Remaining `ai_tasks` reads are
required hint/due, recovery/list and task UI/creation reads; no polling cadence
or task semantics were changed.

### 3.3 `PATCH /ai_task_occurrences` — 3,548 and `GET /ai_task_occurrences` — 1,977 (unchanged)

These are occurrence state transitions (claim/transition retries, CAS updates,
waiting-answer/result persistence) and reads needed for occurrence idempotency,
recovery, history and scheduler execution. The existing R1–R6 optimizations
already pass the current task/occurrence snapshots through execution to avoid
redundant reads. Source review found no safe, general removal of the remaining
calls without weakening CAS, retry or recovery guarantees, so they are left
unchanged. The task/occurrence regression suites pass.

### 3.4 `GET /bot_settings` — 2,721 requests (partially optimized)

These reads are document loads for the various `bot_settings` JSON keys, plus
the pre-write `SELECT key` in `_bot_settings_put_sync`. The latter is removed by
the atomic upsert. Remaining reads are required to load documents into their
caches (startup, cache misses/explicit reloads) and to support the existing
readable/error distinction; no stale-cache bypass or removal of necessary reads
was introduced.

### 3.5 `GET /panel_settings` — 1,796 requests (unchanged)

`panel_settings_repository.load()` is used by `settings_service` startup/
write-through reloads and by the fail-closed outbound-bandwidth accounting path
(read-before-reserve/confirm). These reads are required for the documented
cache consistency and bandwidth governor guarantees. Skipping or caching them
would change persistence/fail-closed behavior without proof that the calls are
redundant; they were left unchanged.

### 3.6 `GET /bio_state` — 1,459 and `GET /username_state` — 1,443 (unchanged)

The Bio and Username `ProfileEngine` updaters call their per-field state read
once per shared Profile Scheduler minute tick (plus startup/resume/web uses).
That cadence is owner-facing behavior and the reads are required to detect
inactive state and deduplicate unchanged rendered values. No polling or profile
behavior was changed.

## 4. Implemented fixes and source-level effects

1. `backend/ai/chat_interaction.py`
   - `_storage_record()` omits only byte-identical duplicate fields before JSON
     serialization: `display_prompt == prompt`, `response_text ==
     "".join(rendered_chunks)`, and `rendered_chunks == [companion_text]`.
   - `_sanitize_record()` reconstructs omitted aliases on read, preserving old
     document compatibility and existing callers.
   - `register_request()` accepts initial fields; `attach_edit_interaction()`
     now performs one register+`edit_ready` write before the Helper send and the
     completion write after it (two writes instead of three).
   - `update_request()` returns success with no database write when no field
     except `updated_at` changed.
2. `backend/db/client.py::_bot_settings_put_sync`
   - Uses one atomic Supabase upsert on `key` when the client supports it;
     falls back to the original select+insert/update path for clients without
     `upsert`.
3. `backend/ai/database/task_repository.py`
   - Adds `next_run_hint_state()` for base/in-memory and Supabase repositories;
     Supabase distinguishes an empty successful read from a failed read.
4. `backend/ai/task_scheduler.py`
   - Uses the known/unknown hint state so an idle or future wake skips the
     redundant due-task query, while a failed hint still falls back to it.
5. Tests
   - New `tests/test_supabase_bandwidth_hotspots.py` (14 tests).
   - Updated the existing Anti-Edit fake upsert shape and scheduler idle-wake
     expectations to match the intended new behavior.

No workaround touches Saved Messages, introduces another client/loop/scheduler,
changes schema/SQL/migrations, or accesses production accounts.

## 5. Reproducible test evidence

The new tests drive the real application paths with transport doubles. They
measured these exact payload sizes (UTF-8 bytes of the serialized document and
of the wrapped `{"value": ...}` HTTP body shape; the test helper is reproducible
in `tests/test_supabase_bandwidth_hotspots.py`):

| Scenario | Legacy full record | Optimized stored record | Reduction |
|---|---:|---:|---:|
| Replace: 4,096-char prompt + 20,000-char answer (`display_prompt == prompt`, `response_text == rendered_chunks[0]`) | 48,822 B document / 48,918 B body | 24,694 B document / 24,782 B body | 49.3% body |
| Edit companion: 4,096-char prompt + 12,000-char distinct answer + short companion body (`rendered_chunks == [companion_text]`) | 20,917 B document / 21,019 B body | 16,736 B document / 16,827 B body | 19.9% body |

A later small status update (`closed`) on the Replace document sent a 24,779 B
body, confirming the large duplicate fields are not reintroduced. Edit attach
writes dropped from three document writes to two, with the first write before
the Helper send and the second after it. A no-op `update_request` performs zero
writes; reopening a callback view performs zero writes.

Other test-verified counts:

- `_bot_settings_put_sync`: 1 upsert per write with no pre-write select (was
  1 select + 1 insert/update); fallback still uses select then insert/update;
  one failed upsert is reported once without a second write attempt.
- Idle scheduler wake with no active task: 2 repository reads (`retries` 1,
  `hint` 1, `due` 0), down from 3 (the previous due query is skipped).
- A failed hint read still runs the due query; a known future hint also keeps
  its existing skip behavior.
- Credential lookup on an RPC failure records one attempt and returns the
  environment credential.
- Concurrent updates to two interaction records preserve both records; a
  failed write leaves the cache unchanged and one later retry succeeds without
  a duplicate write.
- A small `content_language` setting write sends a small isolated document and
  leaves the large interaction document byte-for-byte unchanged.

## 6. Verification results and limits

- Focused new + scheduler tests: 23 passed.
- Broader relevant suite (chat interaction, Anti-Edit, scheduler/task
  efficiency/optimizations/reliability, Todo lifecycle, STT credential pool,
  credential vault): 464 passed.
- Post-integration focused suite including the remote Appearance fixes
  (`test_appearance_video.py`, `test_history_panel.py`,
  `test_panel_update_delivery.py`, task suites and the new hotspot suite):
  587 passed.
- Full suite after the forward-only merge of `origin/main` `84c2b97`:
  **9,032 passed, 27 skipped, 0 failed** in 188.51 s.
- `python3 -m compileall -q backend tests` and `git diff --check` passed.

These are offline source/test results only. No live Render/Supabase measurement
was available, so no production bandwidth decrease is claimed. The supplied
92.33 MB PATCH-window figure is evidence of the problem, not a post-fix
measurement.

## 7. Remaining uncertainty and production verification

- Exact per-key/per-reason attribution of all 1,943 PATCH bodies (especially
  the 482 small bodies) requires production request logs with keys or payload
  samples; it cannot be derived from source alone.
- The 5,606 `POST /rpc/api_credential_pool` calls have no proven per-request
  source trigger in this tree; production call-stack/runtime instrumentation is
  needed before any further change.
- After a separate deployment, production logs should compare `bot_settings`
  PATCH counts and body bytes, `GET /bot_settings`, `GET /ai_tasks` idle-wake
  `list_due_tasks` attempts, and overall Supabase/request-body totals over
  comparable windows. Only that comparison can confirm a bandwidth change.
- Existing production settings, task scheduling, credential fallback and retry
  behavior should be spot-checked after deployment; offline tests preserve them
  but are not live verification.

## 8. Render/Telegram egress coverage map and latest outbound pass (2026-12-29)

Base: `0037863a05c9cc205d8195bce549dae524588541` on clean `main`.

### 8.1 What is measured (source-backed)

| Traffic path | Source seam | What the counter means | Exact vs estimate |
|---|---|---|---|
| AI provider requests | `httpx.AsyncClient` hooks in `ai/providers/openai_compat.py`, `ai/providers/gemini.py`, `ai/providers/exa_search.py` | HTTP request body bytes from `Content-Length`; response body consumption counted separately as inbound | Exact payload; headers/TCP/TLS excluded; unknown length is unmeasured |
| Provider/model discovery | `ai/discovery.py`, `ai/model_discovery.py` | `/models` request body (usually none) and response consumption, labels `ai_discovery` | Exact body only |
| STT/TTS/media HTTP | `services/openai_tts_engine.py`, `grok_tts_engine.py`, `speechmatics_tts_engine.py`, `gemini_tts_engine.py`, `groq_stt_engine.py`, `speechmatics_stt_engine.py`, `gemini_media_engine.py` | HTTP body bytes and inbound response consumption | Exact body only |
| Web fetch | `services/web_fetch_service.py` (`other_known_http`/`web_fetch`) | HTTP request body | Exact body only |
| Render API | `services/render_bandwidth_service.py`; `services/render_bandwidth_sources_diagnostic.py` (hooked in this pass) | HTTP request body/response consumption label `render_api`/`render` | Exact body only |
| Supabase REST/PostgREST | `db/transport.py::HTTP1Session` through `sync_client_kwargs("supabase_rest", "postgrest")` | Request body bytes and response consumption for every call through the shared PostgREST transport; operation labels group repository calls | Exact body only |
| Telegram uploads | `egress.telegram_upload` call sites in `save_service.py`, `retrieve_service.py`, `ai/tools/delivery.py`, `telegram_api/media.py` | Telethon cumulative `progress_callback` deltas for one logical upload | Exact file payload approximation; not MTProto/RPC bytes |
| Telegram downloads | `egress.record_telegram_download` call sites | Completed payload file/bytes | Inbound channel only; never added to outbound |
| Telegram transport | `egress.telegram_connection_class` in `bot/client.py` and `helper/client.py` (only when `RENDER_EGRESS_ATTRIBUTION=1`) | `len()` of encrypted data passed to/returned by Telethon `Connection.send/recv` per role | Exact framed MTProto data handed to connection; excludes TCPFull framing, TLS, TCP/IP, DNS, retransmits |
| Telegram RPC categories | `runtime/telethon_traffic.py` wrappers on existing sender queue and connection `send` (always-on, same 5-minute diagnostics summary) | Per-role encrypted payload bytes classified by queued RPC request type; homogeneous batch exact, mixed batch estimated by plaintext share, direct/unbatched sends unclassified | Exact/estimated/unclassified are distinct fields |
| Application HTTP responses | `AppResponseMiddleware` in `web/app.py` | ASGI `http.response.body` bytes emitted by this process; fixed route label | Exact body bytes; inbound to Render edge, not client egress |

### 8.2 Known unmeasured traffic and exact gaps

- **TCP/IP, TLS, HTTP headers, DNS, ACKs/retransmissions, kernel buffering and
  connection close overhead.** No instrumentation sees these layers; httpx
  hooks count only bodies, Telethon transport counts MTProto data, and the ASGI
  middleware counts response body bytes only. No global socket interception was
  added.
- **HTTP clients inside SDKs.** `supabase-py`/`storage3` creates its own HTTP
  clients for Supabase Storage and auth/GoTrue calls; only `HTTP1Session` for
  PostgREST is hooked. Storage upload payloads are manually recorded as exact
  `supabase_storage` bytes in `appearance_service.py` and
  `anti_edit_delete_service.py`, but remove/list/download requests and the
  storage SDK client itself are not generically measured. Supabase auth calls
  are likewise uninstrumented.
- **Telegram protocol internals.** Telethon's encrypted `connection.send`
  payload includes MTProto encryption framing/session metadata; the available
  layer cannot split application content from MTProto framing without invasive
  protocol changes, so RPC bytes are not claimed as application-content bytes.
  TCPFull adds a 12-byte length/sequence/CRC frame; the always-on stream counter
  sees those framed bytes, while RPC and opt-in transport counters see the
  pre-TCPFull encrypted payload. TLS/TCP/IP/DNS remain outside both.
- **RPC batch ambiguity.** Telethon packs requests into a batch and encrypts the
  batch as one payload. A one-category batch is exact; a mixed batch is marked
  `mixed_batches`/`mixed_payload_bytes` with proportional estimates by
  plaintext size and cannot be split exactly without changing Telethon. Direct
  `connection.send` calls with no recorded RPC batch are `unclassified`.
- **Other transport shapes.** ASGI websocket outbound messages, process startup/
  shutdown connections, Render edge/health overhead outside this process, and
  any uninstrumented background OS/service traffic are not covered. Search of
  runtime `backend/` code found httpx async/sync clients, Telethon, and the
  Supabase SDK clients above; `tools/stt_benchmark.py` wraps `httpx.Client` only
  for a benchmark tool, not runtime traffic.

### 8.3 Latest pass findings

- **Stored maintenance results (WS1):** `model_refresh.last_result` and
  `model_testing.last_result` persisted redundant provider-level change arrays,
  display-name/skip boilerplate and a duplicate nested testing summary. Storage-
  only compaction now removes only those redundant fields while preserving live
  return values, summary counters, partial failures, recovery/cooldown fields,
  cooldown counts and `provider_update.providers`. The production-like offline
  fixture (160 live waits, 16 providers) measured 30,553 -> 25,899 bytes for the
  runtime document and 34,216 -> 29,022 bytes for the simulated PostgREST body;
  these are synthetic fixture sizes, not production savings.
- **Duplicate `/models` requests (WS2):** `probe_provider()` is a lightweight key
  validation (10s timeout, Gemini `pageSize=1`, ignores the response body,
  classifies non-auth failures as `available_unverified`), while
  `fetch_models(force_refresh=True)` must retrieve and parse the complete
  catalog (15s timeout, Gemini pagination `pageSize=100` up to 10 pages, records
  module-level fetch status/source/error/cache, falls back to the curated
  catalog). Reusing one response would change validation semantics, timeout,
  pagination/catalog completeness or error classification, so it was left
  unchanged. Regression tests through real httpx transport doubles confirm the
  existing request counts and failure/cooldown/quarantine behavior.
- **Telegram attribution (WS3):** always-on RPC category counters were added to
  the existing `telethon_traffic` instrumentation without a new client, update
  loop, session, listener or scheduler. Logs contain bounded counts and category
  names only; no message contents, credentials, sessions, files or identifiers.
- **Coverage fix (WS4):** the opt-in Render bandwidth-sources diagnostic created
  an unhooked `httpx.AsyncClient`; it now passes
  `egress.async_client_kwargs(egress.RENDER_API, "render")`. All other gaps in
  8.2 remain explicitly documented rather than hidden behind a global socket
  interceptor.
