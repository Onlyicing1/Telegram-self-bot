# B1 — Egress Attribution Investigation

**Investigation date:** 2026-11-29
**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS Telegram self-bot)
**Branch:** `main`
**Commit examined:** `050446f379920d8643d01d43a450b4bb0c1b64fe`
**Worktree:** clean for tracked files; one pre-existing untracked test file (`tests/test_runtime_session_terminal.py`) was present before this task and was not touched, staged or committed.
**Status:** Investigation completed. No production code, test, dependency, runtime configuration, environment variable, SQL, feature behavior or scheduling cadence was changed. No optimization or instrumentation was implemented.

**Evidence labels used throughout**

| Label | Meaning |
|---|---|
| **VERIFIED** | Directly established from the current source/tests at the examined commit. |
| **MEASURED** | Actual measured data with a stated method and window. The only production measurements available to B1 are recorded observations from the repository's own earlier investigation (commit `0ae8434`), not fresh measurements by B1. |
| **ESTIMATED** | Arithmetic or inference from verified source, with the method shown. Never presented as a measurement. |
| **UNKNOWN** | Cannot be established from the available evidence. |

---

## 1. Investigation title and date

**B1 — Egress Attribution Investigation**, performed on 2026-11-29 against commit `050446f379920d8643d01d43a450b4bb0c1b64fe`.

This document replaces the previous `INVESTIGATION.md` (R1/R2/R3 request-count work) in full. Nothing from that document is carried forward as fact without re-checking it against the current source; where current source contradicts it, the correction is stated.

---

## 2. Repository, branch and verified commit examined

| Fact | Value | How verified |
|---|---|---|
| Remote | `https://github.com/Onlyicing1/Telegram-self-bot.git` | `git remote -v` |
| Branch | `main` | `git branch --show-current` |
| HEAD | `050446f379920d8643d01d43a450b4bb0c1b64fe` | `git rev-parse HEAD` |
| Base for this task | Remote `main` at the same commit | `git fetch origin` + `git rev-parse FETCH_HEAD` |
| Tracked worktree | Clean before this investigation | `git status --porcelain` |
| Unrelated pre-existing change | `?? tests/test_runtime_session_terminal.py` (untracked) | `git status --porcelain`; preserved, never staged |
| Files this task may change | `INVESTIGATION.md`, `IMPLEMENTATION_REPORT.md` | Task contract; project phase pattern |
| `ROADMAP.md` | Untouched | Confirmed in final diff |

The investigation is based on the current repository at `050446f`, not on a prior report's description of it. The prior `INVESTIGATION.md` was read only to locate the repository's own historical production observation, and that observation is labelled **MEASURED (recorded, not re-measured)** wherever it is used.

---

## 3. Executive summary

1. **There is no source-backed basis for naming any subsystem the largest outbound-byte consumer.** The application has no per-subsystem, wire-level byte attribution. The only platform-level split ever recorded in the repository (`trafficSource`: `nat` vs `http`) is aggregate, not attributable to Supabase, Telegram, an AI provider or a media operation.

2. **The one recorded production observation is strongly asymmetric:** NAT/service-initiated traffic was `5,559,025,983` bytes (≈5.56 GB, ≈99.8% of reported points) while `http` serving traffic was ≈9–10 MB. That is **MEASURED** in the earlier investigation's window, but B1 did not re-measure it and the exact collection dates are not restated in the repository.

3. **Measured application request-body bytes were tiny in that same window** — 7–9 KB per five minutes. If sustained, that is ≈60–78 MB over 30 days, i.e. **at most ≈1.1–1.4%** of the 5.56 GB platform total. Consequently **≥98.6% of the platform total was not application request-body payload as measured by the existing body-only counters**. That remainder includes HTTP headers, TLS/TCP/MTProto framing, transfers on paths the body hooks do not see (notably Telegram self-client MTProto), and any traffic outside the hooked HTTP clients. The existing evidence cannot divide that remainder further.

4. **The outbound path that scales most directly with message volume is a PostgREST GET issued once for every new Telegram message event that reaches the handler** (`TaskEventDispatcher.handle_event` → `list_event_tasks`), supplemented by fixed background polling: the task scheduler issues three PostgREST queries per wake (≤60 s), the heartbeat refreshes the Render/Supabase bandwidth policy about every five minutes, and an open dashboard tab issues three HTTP requests (four PostgREST queries) every 30 seconds. These are **VERIFIED paths**, but their real production volume is **UNKNOWN** except for the earlier aggregate operation rate (≈2,300–2,600 operations per 5 minutes).

5. **Per-operation byte ceilings are dominated by media, not by text/JSON:** a Deep Save upload can carry up to the configured `max_deep_save_mb` (default 50 MiB, DB-bounded 1–500 MiB) per file; an album can carry up to 10 such members; Gemini STT can transmit up to 20 MiB of audio per payload, with up to 4 chunks, 3 passes and 2 attempts per chunk plus cross-provider fallback; appearance Storage upload is 25 MiB; OCR sends at most 8 MiB, base64-expanded to ≈10.7 MiB. These are **VERIFIED upper bounds**, not observed volumes. The recorded body figure, if it covered all hooked categories, argues against large application-body transfers in that window; either way, the ceilings cannot be used to rank actual consumption.

6. **The existing egress attribution is opt-in and body-only.** `RENDER_EGRESS_ATTRIBUTION` must be exactly `"1"`; it measures HTTP `Content-Length` request bodies and inbound response bodies for hooked `httpx` clients, plus Telegram file upload/download payloads. It does **not** measure HTTP headers, TLS/TCP, MTProto framing, Telegram control RPCs, Supabase Storage downloads, web responses served to clients, or the Render diagnostic's own requests. It is process-local (lost on restart/deploy) and disabled by default.

7. **A verified code-level amplification exists in the AI path:** every AI request renders the full tool contract twice — once as a compact text block inside the system prompt (`dispatcher._render_tool_schemas`, documented as ≈1.9k tokens for the full registry) and once as the native OpenAI-format `tools` array (58 registered tools). The native serialization is not counted by `prompt_chars`; both are re-sent on every tool round (up to 3), every empty-response retry, and every provider/model fallback attempt. The exact byte size of the native array was not measured by B1.

8. **The web dashboard is the most frequent service→client response path; larger single responses exist (appearance/preview images up to 5 MiB), but they are event-driven. The recorded platform split makes all HTTP serving ≈0.2% of egress in that window.** Its impact depends on how long a tab stays open; no tab-open telemetry exists.

9. **B1 cannot produce a byte-ranked list of subsystems.** It can rank *per-operation ceilings*, *request-count scaling behavior*, and *known measurement gaps*. Producing a real byte ranking requires the B2 instrumentation described in §18, deployed for a defined window, reconciled against Render's aggregate.

---

## 4. Scope and explicit non-goals

### In scope

- Map every controllable outbound path in the current source: PostgREST/Supabase, Telegram (API/RPC and media), AI providers and external APIs, media processing (OCR/STT/TTS/image), Supabase Storage, Render API, web responses, background/scheduled work.
- Trace representative call paths from trigger through caller/service/outbound client.
- Inventory existing measurement/attribution and state exactly what each counter means.
- Separate request counts, request-body bytes, response-body bytes, upload bytes, download bytes, transport overhead and platform-level egress.
- Rank only where evidence supports it, label every estimate, enumerate gaps.
- Replace `INVESTIGATION.md` and, because the project's reporting contract requires a report per phase, replace `IMPLEMENTATION_REPORT.md`.

### Non-goals / prohibited work (all honored)

- No production-code edits, no instrumentation, no tests added/modified, no dependency changes.
- No runtime configuration or environment-variable changes.
- No feature behavior, scheduling interval, polling cadence or task-semantics change.
- No disabling, throttling, pausing or removing functionality.
- No optimization.
- No SQL execution or Supabase modification; `DATABASE_ARCHITECTURE.md` and `ROADMAP.md` untouched.
- No deployment.
- No live traffic-generating experiment or live external call.
- No external web research as a source.
- No assumption that the prior investigation/report is correct.
- No `git rebase`, force-push, history rewrite or destructive cleanup.
- Only the two canonical documentation files may change.

---

## 5. Methodology

1. **State verification first.** Confirmed remote/branch/HEAD/worktree, fetched the remote, and based every claim on files at `050446f`.
2. **Read governing documents:** `AGENTS.md`, `ROADMAP.md` (B1–B6), current `INVESTIGATION.md`, `IMPLEMENTATION_REPORT.md`, and the prior bandwidth investigation at commit `0ae8434`.
3. **Traced source, not grep counts.** For each path: trigger → handler/loop → service → repository/client → external endpoint. Symbols and line anchors are cited in §6 and Appendix A.
4. **Read the measurement modules line by line:** `backend/observability/egress_attribution.py`, `backend/services/outbound_bandwidth_service.py`, `backend/services/render_bandwidth_service.py`, `backend/services/render_bandwidth_sources_diagnostic.py`, plus their tests.
5. **Read subsystem seams:** `backend/db/transport.py`, `backend/db/client.py`, Telegram media helpers, save/retrieve/rename, appearance, anti-edit, STT/OCR/TTS engines and fallbacks, provider manager/dispatcher, web app and dashboard polling, background loops.
6. **Separated dimensions deliberately.** Application body bytes were never converted into wire bytes; request counts were never converted into bandwidth; platform aggregates were never treated as per-subsystem values. Where an inference is made, the label says so.
7. **Used the repository's own recording of production data** (`0ae8434`) only as a labelled historical measurement. No fresh live call was made, and no local test was run merely to create activity.
8. **Validated the document** with `git diff --check`, a full diff review, a changed-file audit, and an explicit check that `ROADMAP.md`, code, tests, dependencies and configuration are untouched.

**Limitations of the method:** no Render/Supabase credentials or shell in this workspace, so the platform split could not be re-read; no production telemetry store is reachable, so historical numbers could not be re-derived; no instrumentation could be added (prohibited), so some questions are answerable only as "unknown".

---

## 6. Egress path map

### 6.1 External destinations and directions

| # | Destination / protocol | Code seam | Direction relevant to Render egress | Trigger |
|---|---|---|---|---|
| 1 | Supabase PostgREST over HTTP/1.1 | `backend/db/transport.py` (`httpx` sync client, attribution hooks), `backend/db/client.py` | Outbound requests + request bodies; responses are inbound | Message events, panels, AI turns, background loops, dashboard API |
| 2 | Supabase Storage over HTTPS | `_db().storage` in `appearance_service.py`, `anti_edit_delete_service.py` | Outbound upload bytes (appearance); downloads are inbound | Owner uploads appearance; anti-edit (default off) |
| 3 | Telegram MTProto (self account, Telethon) | `backend/bot/client.py`, `backend/telegram_api/media.py`, save/retrieve/delivery paths | Outbound RPC frames and uploaded file bytes; downloads are inbound | Owner commands, saved messages, AI replies, keepalive, profile updates, background |
| 4 | Telegram Bot API/MTProto (helper bot, Telethon) | `backend/helper/client.py` | Outbound RPC and messages | Inline panels, settings, callback answers |
| 5 | AI chat providers (OpenAI-compatible family, Gemini, and others) | `backend/ai/providers/openai_compat.py`, `gemini.py`, `you_search.py`; `ProviderManager` | Outbound JSON request bodies (prompt/history/tools); responses inbound | Owner AI turns; scheduled/event AI tasks; private auto-replies |
| 6 | AI media/STT/TTS providers (Gemini, Groq, Speechmatics, OpenAI, Grok, etc.) | `gemini_media_engine.py`, `groq_stt_engine.py`, `speechmatics_*`, `*_tts_engine.py`, `stt_fallback.py`, `tts_fallback.py` | Outbound raw/base64/multipart media; responses inbound | Owner OCR/STT/TTS requests |
| 7 | AI model discovery endpoints | `backend/ai/model_discovery.py`, `backend/ai/discovery.py` | Outbound small GETs | Provider discovery, on demand/scheduled |
| 8 | Render metrics API | `backend/services/render_bandwidth_service.py`, `render_bandwidth_sources_diagnostic.py` | Outbound GET; responses inbound | Heartbeat policy refresh; opt-in diagnostic |
| 9 | Web clients (dashboard, guide, appearance image, health) | `backend/web/app.py`, `src/App.tsx` | **Outbound response bytes** (the only service-served egress path) | Browser polling/loading |
| 10 | you.com search | `backend/ai/providers/you_search.py` | Outbound query; response inbound | Web-search tool |

No other external endpoint was found in the traced paths. DNS and TLS/TCP handshakes are inherent to all HTTP/MTProto paths and are not separately controllable or measured.

### 6.2 Direction correction that matters for interpretation

- For rows 1–8 the **response body is inbound** and does not consume the service's egress allowance. It is tracked by the attribution module as `exact_inbound_bytes`, separately from outbound.
- Row 9 is the opposite: response bodies from this service to a browser **are egress**. No existing counter measures them.
- Telegram **downloads** (media received from Telegram) are inbound; the `/v1/metrics/bandwidth` aggregate can still include the MTProto request/acknowledgement egress associated with them, which is unmeasured at the application layer.
- Render's `trafficSource` vocabulary (`http`, `websocket`, `nat`, `privatelink`) is not defined in this repository. The earlier investigation inferred `nat` = service-initiated outbound (DB, AI, Telegram, outbound HTTP) and `http` = responses served to clients. That inference is **UNKNOWN** as a platform semantic; the source only records the values.

---

## 7. Subsystem-by-subsystem findings

### 7.1 A — Supabase / PostgREST

**Transport and client**

- `backend/db/transport.py` constructs a synchronous `httpx.Client` tuned for HTTP/1.1 (`http2=False`, keep-alive, 25 s read / 10 s connect / 10 s write / 5 s pool) and attaches `egress_attribution` request/response hooks with category `supabase_rest`, label `postgrest` (lines 52–108; hook wiring around line 84). Header bytes are never counted.
- `backend/db/client.py` runs synchronous calls on a 4-worker pool with a 10 s asyncio watchdog and an 8 s HTTP timeout; there is **no automatic retry** for ordinary queries. A failed call may fall back to in-memory repositories (degraded, not production state). The governor's confirm path is the exception: it re-reads/rewrites up to 3 times.
- 189 `table(...)`, `rpc(...)` and `.storage` call sites exist across `backend/`, so a per-call-site enumeration is not useful. The representative high-frequency paths are below.

**High-frequency reads**

| Path | Requests per event | Source |
|---|---|---|
| Task scheduler idle wake | 3 PostgREST: `list_due_retry_occurrences`, `list_due_tasks`, then `next_run_hint` | `backend/ai/task_scheduler.py:23-25`, `:412-430` |
| New message event reaching the handler (both directions) | 1 `list_event_tasks` GET per event, limit 20 | `backend/ai/task_event_dispatcher.py:33`, `:164-165` |
| Owner reply to the bot | +1 answer-state query; non-owner replies do not query | `backend/ai/task_answers.py:113-128` (R1 gate, current) |
| Dashboard poll | 4 PostgREST per 30 s per open tab: `list_saves` does 2 queries, `/api/bio` 1, `/api/logs` 1 | `src/App.tsx:66-70`, `:84`; `backend/db/client.py:1762`, `:1985`; `backend/web/app.py` endpoints |
| AI execution | config/state/session/history/usage/provider-stat reads; exact count varies by turn | `backend/ai/engine/dispatcher.py`, `backend/ai/database/*`, `backend/ai/session/*` |
| Task execution | occurrence CAS, context/state reads, outcome/audit writes; path-dependent | `backend/ai/task_execution.py`, `backend/ai/task_repository.py` |

**Writes**

- `saved_items` insert/update (save/rename/tags/delete), `bot_logs` insert, `panel_settings` updates (settings + governor ledger), `ai_messages`, `ai_tool_history`, `ai_usage`, AI provider stats, task occurrences/runs, anti-edit archive rows.
- Request bodies are JSON. Ordinary rows are small (task payload ≤32 KiB, metadata ≤8 KiB); an anti-edit archive save can carry up to `MAX_ARCHIVE_ROWS = 500` rows × ≤4096 chars (≈2 MB before JSON escaping) in one request, but the feature defaults to `enabled: False` (see 7.6).

**Response sizes (inbound)**

- `list_saves` uses `select("*")` and returns up to the page limit (50 in the API path), so response size grows with caption/media metadata; `list_logs` caps at 100 rows. Neither is compressed at the HTTP layer (no GZip middleware in `backend/web/app.py`), but these are inbound bytes, not egress.
- Task queries use `select("*")` on task tables; bounded by row count.

**Retries / fallback**

- No query retry. In-memory fallback after exceptions can make a failing request invisible as traffic (the failed TCP attempt still occurred but is not counted by the body hook if the request was never sent).
- Governor ledger writes retry up to `_MAX_CONFIRM_ATTEMPTS = 3` (reads + writes + confirm), so a contended policy refresh can issue 5 PostgREST requests instead of 2.

**Attribution coverage:** request count and `Content-Length` body only, when the flag is on; inbound bodies counted as consumed; no headers, no TLS/TCP, no failed-pre-send attempts, no operation-type dimension beyond the single `postgrest` label.

### 7.2 B — Telegram

**Client**

- Self account: Telethon with a stored StringSession, `auto_reconnect=True`, `connection_retries=5`, `retry_delay=1`, `flood_sleep_threshold=60` (`backend/bot/client.py:41-44`). A disconnect can resend an in-flight RPC; Telethon's internal retry is not visible to application counters.
- Helper bot: separate Telethon client (`backend/helper/client.py`); its traffic is not hooked by the attribution module (the `telegram_helper` category exists but no production call site records it).

**Ordinary API/RPC traffic (control plane)**

| Operation | Trigger | Approx payload | Count |
|---|---|---|---|
| `get_me` keepalive | Every 60 s, all day | Tiny request/response | 1,440/day |
| Profile update (`UpdateProfileRequest`) | Profile scheduler, 1/min only while an auto-profile mode is active | Small text/bio | ≤1,440/day (engines off by default) |
| Message send / reply / edit | Owner command or AI reply; panel renders | Text ≤ Telegram limit (4096 chars), panels smaller | Per interaction |
| Panel callback acknowledgement | Every inline button press | Callback answer, tiny | Per click |
| Reaction / delete / read / forward | Owner commands, anti-edit, ghost-seen | IDs, tiny | Per event |
| Entity resolution (`get_sender`) | Private-message scope gate, per incoming private message that passes the no-I/O prefilter | Tiny | Per incoming private message |
| Inline query answers / premium emoji lookups | Panel and emoji features | Small text/document metadata | Per interaction |
| History reads (AI context, anti-edit) | AI turn / deletion event | Bounded windows (context 10×200 chars for Telegram window) | Per turn/event |

Control-plane RPCs are small individually. Their aggregate is **UNKNOWN** because no counter records Telegram RPC operations.

**Media plane (uploads = egress; downloads = inbound)**

| Operation | Path | Bound | Attribution |
|---|---|---|---|
| Deep Save single file | download source → temp file → `send_file` to Saved Messages | `max_deep_save_mb` (default 50 MiB; DB check 1–500 MiB) | Upload tracker, label `deep_save`; download inbound |
| Deep Save album | up to `ALBUM_MAX_ITEMS = 10` members; policy checked once before transfer; each member uploaded, then one grouped send | 10 × per-file limit | Upload tracker per member, label `album_member` |
| Rename saved item | download existing file to temp, re-upload to Saved Messages with new name | Same file size as originally saved | `rename_download` (inbound), `rename_reupload` |
| Voice reply (TTS) | generate audio → `send_voice` | ≤5 MiB audio | `voice` upload; TTS response inbound |
| AI attachment | model-generated file/text → upload | Small, generated content | `ai_attachment` |
| Retrieve / forward saved item | `forward_messages` — Telegram server-side; no re-upload | No file bytes from this service (only the RPC) | None needed |
| Appearance image | owner sends photo → download → Storage upload; Telegram fetches `/appearance/image` for inline panel photo previews | Storage ≤25 MiB; served JPEG ≤5 MiB | Storage upload counted; served image **not** counted |
| Anti-edit media snapshot | `store_media_snapshot` defined at `anti_edit_delete_service.py:1603` but **no call site** | ≤20 MiB if it ran | Dead path; not exercised |

**Retry amplification:** Telethon retries a file part on transient failure; the upload tracker counts only the high-water mark, so re-sent bytes after a restart are **not** added (it measures the logical file, not the wire). A failed upload with no progress is recorded as unmeasured + failed. This is conservative for attribution but understates actual wire bytes on retries.

**Attribution coverage:** file payload bytes for the labeled upload/download seams; no RPC count, no headers/MTProto framing, no helper-bot traffic, no storage-download hook, no retry byte count.

### 7.3 C — AI providers and external APIs

**Routing (`ProviderManager.chat`)**

- Builds a pool of every eligible **(provider, model)** pair: active provider first, then the configured fallback chain, then other registered providers; each provider contributes its configured model plus discovery-fed candidate models, ordered free-first (`backend/ai/providers/manager/manager.py:134-200`).
- Each candidate gets at most **one immediate retry** (`_MAX_RETRIES = 1`, line 66). A semantically empty or contract-violating success fails over to the next candidate without executing tools. Failed candidates enter cooldown/quarantine; the full failure matrix is metadata.
- Consequence: one logical AI turn can produce **many full-payload HTTP attempts** (candidates × up to 2), before the dispatcher's own retries. The number of eligible models is configuration/discovery-dependent and was not measured.

**Dispatcher behavior**

- Per-owner AI request rate limit: 10 requests/minute (`dispatcher.py` around 415–430). This bounds *turns*, not internal provider attempts.
- `MAX_TOOL_ROUNDS = 3` (`dispatcher.py:72`): every round re-sends the accumulated messages **and the native tool definitions** (`chat_kwargs` built at `:442`, passed at `:624`).
- Empty-response retry re-sends the full prompt with a nudge (`:690-705`).
- Tool results are appended; a turn can therefore grow across rounds up to the history/tool-result budgets.
- `prompt_chars` recorded per execution is the **prompt package size only** (`:1490`); it excludes the native tool array and any HTTP wrapper.

**Request payload composition**

| Component | Bound | Source |
|---|---|---|
| System instructions | 2,000 tokens | `backend/ai/prompt/budget.py:34` |
| Tool contract (compact text block in prompt) | ≈1.9k tokens for the full registry, per the dispatcher's own comment | `dispatcher.py:548-553` |
| Native tool definitions (`tools=[...]`) | 58 tools, full JSON schemas; **not measured** | `dispatcher.py:442`, `:2231`; `registry.py` |
| Conversation history | 4,000 tokens | `budget.py:45` |
| Memory | 1,000 tokens | `budget.py:36` |
| Tool results | 1,500 tokens | `budget.py:37` |
| Output | 1,000 tokens | `budget.py:33` |
| Total ceiling | 8,500 tokens, explicitly **not a hard network cap**: never-evictable content (system, tool contract, current request) can exceed it | `budget.py:20-23`, `:32` |

**Verified duplication:** the tool contract is serialized twice in every provider request — compact text inside the system prompt **and** the native `tools` array. Both are re-sent every round, retry, and fallback attempt. The byte cost of the native array is **UNKNOWN**; only the compact block's ≈1.9k-token estimate is documented in source.

**Media providers**

- OCR: source media downloaded from Telegram (inbound), then sent to Gemini inline. `MAX_OCR_INPUT_BYTES = 8 MiB`; images are validated but **not resized** before sending; base64 expands by 4/3 → ≈10.7 MiB payload plus JSON.
- STT: `MAX_STT_INPUT_BYTES = 20 MiB`; audio split into up to `MAX_STT_CHUNKS = 4`; each chunk may be inline (≤`INLINE_PAYLOAD_MAX_BYTES = 15 MiB`) or uploaded via the provider Files API; Gemini allows `STT_MAX_ATTEMPTS = 2` and `STT_MAX_PASSES = 3`; `stt_fallback` allows up to 3 providers / 6 total attempts. One recording can therefore resend the same audio several times.
- TTS: text input ≤1,000 chars (≈1–4 KB); audio response ≤5 MiB (inbound); TTS fallback up to 3 providers / 6 attempts.
- Model discovery: small GETs against provider model lists (`model_discovery.py:386`, `:466`; `discovery.py:405`), category `ai_discovery`.

**Attribution coverage:** per-HTTP-request body (`Content-Length`) and inbound body for hooked `openai_compat`, `gemini`, `you_search`, STT/TTS engines; no header bytes; retries appear as additional operations but are not labeled as retries; fallback attempts appear as operations under the serving provider's label, with no “fallback” dimension; `ai_usage` persists provider-reported prompt/completion tokens (a token proxy, not bytes) per execution.

### 7.4 D — Media processing (OCR, STT, TTS, image)

- **Trigger:** owner request only. There is no automatic OCR/STT of incoming media. The anti-edit media snapshot is dead code (see 7.6), so media is not archived automatically.
- **Pipeline:** Telegram download (inbound) → optional validation/resize (OCR does not resize; appearance does) → provider upload (egress) → response (inbound) → optional Telegram upload (egress).
- **Repeated transfer:** STT can resend each chunk across attempts/passes/providers; OCR is one inline call; TTS sends text only, not audio.
- **Intermediate payload:** base64 inflation applies to Gemini inline media (4/3), not to multipart Groq/Speechmatics (raw bytes) and not to Files API uploads (raw bytes plus multipart framing).
- **Bounds:** OCR 8 MiB in / ≈10.7 MiB encoded; STT 20 MiB total, 4 chunks, 3 passes, 2 attempts, 6 fallback attempts; TTS 1,000 chars / 5 MiB out.
- **Attribution:** `gemini_media` (OCR/STT), `stt_provider` (Groq/Speechmatics), `tts_provider` labels; body bytes only; no chunk/attempt/pass label, so redundant sends are indistinguishable from separate user requests.

### 7.5 E — Storage and other external services

- **Supabase Storage:** appearance upload only in the live path (25 MiB max, exact bytes recorded at `appearance_service.py:1082-1096`). Storage **downloads are not hooked**; the `storage_download` label exists only in the dead anti-edit snapshot path. Bucket list/delete operations are unmeasured (tiny).
- **Render API:** one GET per policy refresh (about every 5 minutes) plus the opt-in diagnostic. Response is inbound; request is tiny (query string + headers). Counted as `render_api` only when the flag is on.
- **you.com:** query text only; counted as `ai_provider`/web-search label when on.
- **No object-store, queue, email, SMS, payment or analytics SDK** was found in the traced paths.

### 7.6 F — Background and scheduled operations

| Loop | Cadence | Outbound effect | Attribution |
|---|---|---|---|
| Task scheduler wake | ≤60 s; min 1 s when a task is due | 3 PostgREST idle; up to 10 due tasks per sweep with full execution traffic | `postgrest` only; no trigger/background label |
| Task pre-ahead preparation | Within 120 s before due | Provider call(s) with `tools=[]`, bounded retries; execution then runs again | `ai_provider`; looks identical to an owner turn |
| Event-triggered tasks | Per incoming message | 1 `list_event_tasks` + executions | `postgrest`; no trigger label |
| Heartbeat | 30 s local tick; policy refresh every 5 min (cache TTL 300 s) | 1 Render GET + 1–4 PostgREST per refresh; optional 6-hourly source diagnostic; attribution flush | `render_api`/`postgrest`; no heartbeat label |
| Keepalive | 60 s | 1 Telegram RPC | None |
| Profile scheduler | 60 s while enabled | 1 Telegram profile update | None |
| Anti-edit | Per eligible private message (default **off**) | Read-all + write-all archive per message; up to 500 rows / ≈2 MB; delete on edit/delete | `postgrest`; no anti-edit label |
| Render source diagnostic | Startup one-shot (flag) + every 6 h (flag) | 1 Render GET | `render_api` if enabled |
| Memory/cleanup/recovery | Local mostly; recovery may re-execute | Path-dependent | None |

**Background invisibility:** no existing dimension distinguishes `interactive` from `background`/`scheduled`/`retry`/`fallback`. A B3 analysis of “how much traffic is background” cannot be answered from current counters.

**Anti-edit correction:** the prior documents describe anti-edit as archiving message **and media**. In current source, `store_media_snapshot` (`anti_edit_delete_service.py:1603`) has no caller; the archive path persists text rows only. The media-upload path described in older documentation is not live.

---

## 8. Existing instrumentation and measurement coverage

### 8.1 `backend/observability/egress_attribution.py`

| Property | Value |
|---|---|
| Enablement | `RENDER_EGRESS_ATTRIBUTION` must equal exactly `"1"` (`ENV_FLAG`, line 69); default off |
| Categories | `telegram_self_upload`, `telegram_download`, `telegram_helper` (defined, no call site), `supabase_rest`, `supabase_storage`, `ai_provider`, `ai_discovery`, `stt_provider`, `tts_provider`, `render_api`, `other_known_http` |
| Labels | Closed vocabulary (`deep_save`, `album_member`, `voice`, `rename_reupload`, `ai_attachment`, `postgrest`, `storage_upload`, `gemini_media`, `render`, `helper`, provider names, download labels, …); anything else becomes `other` |
| HTTP measurement | `httpx` request hook records `Content-Length` of the request body; response hook counts bytes as the response stream is consumed. Chunked/unknown-length is recorded as **unmeasured**, never estimated |
| Telegram upload | `TelegramUploadTracker` counts positive deltas of Telethon's cumulative progress callback; a restart from zero adds nothing; one operation per logical upload; failure recorded |
| Telegram download | `record_telegram_download` records the file size as **inbound**, not egress; unavailable size = unmeasured |
| Telegram RPC/framing | Not measured; the module docstring says MTProto request/acknowledgement egress remains unmeasured |
| Persistence | Process-local dictionaries `counts` (5-min) and `_month_counts` (month-to-date); lost on restart/deploy |
| Output | Aggregate log lines every 300 s (`FLUSH_INTERVAL_SECONDS`), status hourly, plus shutdown |
| Bounds | Closed category/label vocabulary prevents cardinality growth; one summary per category/label per interval |
| Failed attempts | HTTP: counted as operations, with `failed_operation_count` when status ≥400; body bytes still counted. Upload: failed flag, bytes up to failure |
| Retries | HTTP retries are separate operations; Telegram upload restart bytes are **not** double-counted (logical payload only) |
| Duplicate traffic | Indistinguishable — no request/response hash, no repeat flag |
| Omissions | HTTP headers, TLS/TCP, HTTP/2 (disabled), MTProto control and framing, helper bot, Storage downloads, web responses, Render diagnostic fetch when disabled, failed-before-send attempts, chunked bodies |

`tests/test_egress_attribution.py` (28 tests) documents the body-only/inbound/disabled-by-default semantics, including that a disabled tracker adds no callback.

### 8.2 `backend/services/outbound_bandwidth_service.py`

| Property | Value |
|---|---|
| Purpose | Reservation ledger + staged policy + independent 4 GB monthly hard stop |
| Activation | Always active for the guarded seams; no feature flag |
| What is “bytes” | The **declared payload size** passed by the caller before transfer (`reserve_outbound_bytes(_sync)`), not wire bytes, not headers |
| Guarded seams | Telegram media uploads (deep save, album member, rename, voice, AI attachment), appearance Storage upload; text ≤32 KiB exempt |
| Persistence | `panel_settings` JSON state: daily and monthly totals + periods + policy floor; **no per-category totals** (category appears only in logs) |
| Failure behavior | Reservation is taken before transfer and never refunded, so failed uploads still count (conservative). `daily 150,000,000`, `monthly 4,000,000,000`, hard stop at 4 GB |
| Retries | A retried application-level governed operation can reserve again if the caller calls reserve again; Telethon's internal part retries are inside one reservation |
| Attribution use | Monthly/daily **reserved payload** total only; cannot answer “which subsystem” |

### 8.3 `backend/services/render_bandwidth_service.py`

| Property | Value |
|---|---|
| Source | Render `/v1/metrics/bandwidth` with `startTime`/`endTime`/`resource` |
| Output | `monthly_used_bytes`, `expected_hours`, `missing_hours`, `coverage_complete`, per-point list; sums hourly points |
| Granularity | Aggregate service egress; **no trafficSource, no subsystem** |
| Caching | 5-minute cache via governor; 3-hour maximum trusted staleness |
| Activation | Requires Render API key/service ID; returns unavailable without them. The key is not in `render.yaml`; production may set it manually — **UNKNOWN** |
| Caveats | Partial month flagged; missing hours are not zero-filled; summation assumes hourly-delta semantics (not documented in-repo); 30-day lookback caps the window |

### 8.4 `backend/services/render_bandwidth_sources_diagnostic.py`

| Property | Value |
|---|---|
| Source | Render `/v1/metrics/bandwidth-sources` |
| Output | per-source totals (`total`, `http`, `websocket`, `nat`, `privatelink`) |
| Enablement | `RENDER_BANDWIDTH_SOURCES_DIAGNOSTIC == "1"`, default off; absent from `render.yaml` |
| Cadence | One bounded request at startup when enabled (fixed forensic window `2026-11-07T00:00Z`–`2026-11-13T00:00Z`, `_WINDOW_START/_WINDOW_END` lines 36–38) and every 6 h via heartbeat with the current-month window (`_window_for`, line 454) |
| Measurement | External platform aggregate; **no subsystem attribution**; does not hook its own request through the body counter |
| Caveat | Once the fixed window falls outside Render's 30-day lookback, the startup call will legitimately return no points |

### 8.5 AI-specific measurement

| Counter | What it measures | Not measured |
|---|---|---|
| `prompt_chars` (engine metrics) | Serialized prompt package characters (system + history + memory + current request + compact tool block) | Native `tools` array, HTTP headers, retries/fallbacks as separate prompts, response size |
| `ai_usage.prompt_tokens` / `completion_tokens` | Provider-reported token usage per execution; `token_source` actual/estimated/unavailable | Bytes; per-attempt split; fallback attempts; tool-schema duplication separately |
| Provider stats / failure matrix | Attempt outcomes, latency, fallback metadata | Bytes |
| `ai_usage` persistence | PostgREST insert per execution | Process-independent totals are per-execution, not per-byte |

`prompt_chars` and token counts are useful **proxies** but are not interchangeable with wire bytes. A token is not a byte, and the native tool contract is outside both counters.

### 8.6 Coverage matrix (by required dimension)

Legend: **Y** = measured for the hooked path; **P** = partial; **N** = not measured.

| Path | Request count | Request body bytes | Response body bytes (inbound) | Upload bytes | Download bytes | Transport overhead | Platform egress |
|---|---|---|---|---|---|---|---|
| PostgREST | Y (ops) | Y (Content-Length) | Y (consumed) | n/a | n/a | N | Aggregate only |
| Supabase Storage | P (upload ops only) | Y (upload) | P (upload response) | Y (appearance) | N | N | Aggregate only |
| Telegram self RPC | N | N | n/a | n/a | n/a | N | Aggregate only |
| Telegram media upload | P (per logical upload) | n/a | n/a | Y (logical file) | n/a | N | Aggregate only |
| Telegram media download | P | n/a | n/a | n/a | Y (inbound) | N | Aggregate only |
| Telegram helper | N | N | n/a | N | N | N | Aggregate only |
| AI chat | Y (HTTP ops) | Y (body) | Y (inbound) | n/a | n/a | N | Aggregate only |
| AI media/STT/TTS | Y (HTTP ops) | Y (body) | Y (inbound) | P (body counts encoded/raw as sent) | n/a | N | Aggregate only |
| Render API | Y | Y | Y | n/a | n/a | N | n/a |
| Web responses | N | n/a | n/a | n/a | n/a | **N** | `http` aggregate only |

**Key takeaway:** the matrix is strong on **application request bodies** and weak on **everything that made up ≥98.6% of the recorded platform total** (headers/framing/MTProto/unhooked paths).

---

## 9. Request-count evidence

### 9.1 Source-derived fixed rates

| Source | Rate | Requests/day | Evidence |
|---|---|---|---|
| Task scheduler idle wake | 3 per wake, wake ≤60 s | ≈4,320 | `task_scheduler.py:23-25`; 1,440 × 3 |
| Heartbeat policy refresh | 1 Render GET + 1–4 PostgREST per 5 min | 288 Render + 288–1,152 PostgREST | `heartbeat.py:186-195`; `outbound_bandwidth_service.py:506-529` |
| Keepalive `get_me` | 1/min | 1,440 Telegram RPC | `keepalive.py:28-32` |
| Profile scheduler | 1/min while an auto-profile engine is active | ≤1,440 Telegram | `backend/profile/scheduler.py` |
| Source diagnostic | 4/day when enabled | 4 Render | `render_bandwidth_sources_diagnostic.py:539` |
| Dashboard (one open tab) | 3 HTTP + 4 PostgREST per 30 s | 8,640 HTTP + 11,520 PostgREST | `src/App.tsx:66-70`, `:84`; `db/client.py:1762`, `:1985` |
| New message event | 1 PostgREST GET | Scales with message-event volume | `task_event_dispatcher.py:164-165` |
| Owner reply | +1 PostgREST | Scales with owner replies | `task_answers.py:113-128` |
| Anti-edit (enabled) | ≈3 (dedicated table) to 9 (legacy shards) PostgREST per eligible private message (read + write + delete) | Scales with private messages | `anti_edit_delete_service.py:204-208`, `:959-971`; prior trace at `0ae8434` |

These are **arithmetic from source cadences**, not production observations. They assume the process is continuously awake (Render web service) and do not include Telethon's internal pings, Render health checks, retries, or task executions.

### 9.2 Historical aggregate rate (recorded, not re-measured)

The prior investigation recorded **≈2,300–2,600 outbound operations per 5 minutes** (≈7.7–8.7 ops/s) in its measurement window. That is the only production request-rate evidence in the repository. It is consistent with a message-rate-driven path (one event query per message plus AI/DB work) but **does not identify** which operations composed it. No per-operation breakdown was recorded.

### 9.3 What request counts can and cannot support

- They can show **which paths scale with what** (per message, per reply, per open tab, per minute).
- They cannot show bandwidth: a 10-request/s stream of tiny GETs and a 0.01-request/s stream of 50 MiB uploads are opposite ends of the same count axis.
- The per-message event query is the clearest path whose count scales directly with new-message events; it is therefore a **plausible** contributor to the historical operation rate, but not a verified one.

---

## 10. Payload-byte evidence

### 10.1 Bounds by operation (all VERIFIED unless labelled)

| Operation | Request-body / upload bound | Notes |
|---|---|---|
| PostgREST GET | 0 body; headers only | Query string in URL; HTTP/1.1 headers |
| PostgREST write (ordinary) | Task payload ≤32 KiB; metadata ≤8 KiB; JSON rows | Source-level size gates |
| PostgREST write (anti-edit archive) | 500 rows × ≤4096 chars ≈2 MB, plus delete request | Feature default off |
| Telegram text send/edit | ≤4096 chars ≈4 KiB plus entities | Telegram platform limit |
| Telegram media upload | `max_deep_save_mb` (default 50 MiB; DB 1–500 MiB) per file | Per-file policy gate |
| Telegram album | 10 members × per-file limit | `ALBUM_MAX_ITEMS = 10` |
| Telegram voice | ≤5 MiB audio | `delivery.py` / voice path |
| AI chat request | Prompt package ≤8,500 tokens declared, not a hard cap; plus native tool array; history ≤4,000, memory ≤1,000, tool results ≤1,500, output ≤1,000 | `budget.py` |
| Tool contract duplication | Compact block ≈1.9k tokens + native array of 58 tools | Native size **UNKNOWN** |
| OCR | ≤8 MiB raw → ≈10.7 MiB base64 inline | `media_service.py:213`; `gemini_media_engine.py:704` |
| STT | ≤20 MiB raw; chunked ≤4; attempts/passes/fallback as above | `media_service.py:246`, `:283`; `gemini_media_engine.py:311,329,345`; `stt_fallback.py:135,144` |
| TTS request | ≤1,000 chars | `tts_service.py:82-95` |
| TTS response | ≤5 MiB (inbound) | `tts_service.py` |
| Appearance Storage upload | ≤26,214,400 bytes (25 MiB) | `appearance_service.py:109` |
| Appearance served JPEG | ≤5 MiB photo; 320 px thumb | `appearance_service.py:137-143` |
| Dashboard API response | ≤50 saved rows (`select("*")`) / 100 log rows / bio state | `db/client.py:1762`, `:1985`; `web/app.py` |
| Guide static | ≈73 KB | `web/guide` |
| Render API request | Tiny GET | Query + headers |

### 10.2 Measured application bodies (historical)

| Metric | Recorded value | Source/quality |
|---|---|---|
| Outbound application bodies | ≈7–9 KB per 5 min | **MEASURED**, prior investigation (`0ae8434`); not re-measured |
| Operation count | ≈2,300–2,600 per 5 min | **MEASURED**, same window |
| Implied average measured body per operation | ≈2.7–3.9 bytes | **ESTIMATED** (7,000/2,600 to 9,000/2,300); consistent with mostly bodyless GETs and says nothing about wire bytes |

**Interpretation:** the body counter is not a wire measurement. A typical PostgREST GET has **zero body** but hundreds of bytes of request headers; a Telegram upload is counted as file bytes but its MTProto framing/acknowledgements are not. The historical ratio (tiny bodies vs multi-GB platform total) is exactly what a header/framing-dominated workload looks like, but the source cannot prove that decomposition.

### 10.3 AI duplication evidence

- The compact tool block is inserted into `PromptSection.TOOL_METADATA` (`builder.py:360-379`) and the native definitions are passed separately as `tools` in `chat_kwargs` (`dispatcher.py:442`).
- The dispatcher comment states the full registry renders **≈1.9k tokens** in the compact block (`dispatcher.py:548-553`); the budget docstring says the 55-tool contract alone can exceed the whole 8,500-token ceiling.
- 58 tools are registered in `create_default_registry` (`registry.py:200+`; count from `grep -c "registry.register"` in that function).
- Therefore every AI request carries **two representations of the same contract**, and every round/retry/fallback re-sends both. The byte cost of the native array was not measured; it is **UNKNOWN**, not zero.

---

## 11. Upload/download evidence

### 11.1 Egress uploads

| Path | Bytes measured? | What exactly | Retry counted? | Header/framing counted? |
|---|---|---|---|---|
| Telegram Deep Save / album / rename / voice / AI attachment | Yes (logical file bytes) when flag on | Telethon progress high-water mark | No (restart adds nothing) | No |
| Supabase Storage appearance upload | Yes (exact `len(data)`) | Raw object bytes | No (single attempt) | No |
| AI media provider | Yes (`Content-Length` of encoded body) when flag on | Raw or base64/multipart body as sent | Each attempt separately | No |
| PostgREST writes | Yes (`Content-Length`) when flag on | JSON body | Each retry separately | No |
| Web responses | No | — | — | No |

### 11.2 Downloads (inbound; not egress)

| Path | Measured? | Notes |
|---|---|---|
| Telegram media downloads | Yes, `exact_inbound_bytes`, labels `save_download`, `album_download`, `rename_download`, `ocr_download`, `appearance_download`, `voice_download` | File size; used to compute media policy; not egress |
| Provider responses | Yes, inbound body count as consumed | Excludes headers |
| PostgREST responses | Yes, inbound body count as consumed | Excludes headers |
| Supabase Storage downloads | **No** | Appearance reads from Storage are not hooked |
| Telegram document/photo metadata | n/a | Small control responses, unmeasured |

### 11.3 The inbound/outbound asymmetry that decides the ranking

The single largest recorded number (5.56 GB) is **service egress**. On the Telegram side, file **downloads** are inbound and therefore cannot explain it; only uploads can. On the provider side, request bodies are egress and responses inbound. On the web side, responses are egress. This asymmetry is why “most bytes transferred by the app” (dominated by inbound media) is not the same question as “most outbound egress”.

---

## 12. Platform-level measurement evidence

### 12.1 What the platform exposes

- `trafficSource` split: `total`, `http`, `websocket`, `nat`, `privatelink`. The repository does not define these terms; the platform's own documentation would be needed to treat them as semantics, and external research was out of scope.
- Aggregate service bandwidth only; no route, provider, query or operation labels.
- Hourly points; the reader sums them and reports missing hours rather than zero-filling.

### 12.2 Recorded production observation (MEASURED, historical)

| Item | Recorded value | Notes |
|---|---|---|
| NAT | `5,559,025,983` bytes (≈5.56 GB, ≈5,559.03 MB) | ≈99.8% of reported points |
| HTTP | ≈9–10 MB | ≈0.2% |
| Application request bodies | ≈7–9 KB per 5 min | Body-only counters |
| Operations | ≈2,300–2,600 per 5 min | Aggregate |
| Diagnostic coverage | 225 points, 368 missing hours | As reported then |
| Governor tier | `tier=90` at ≈5.61 GB | Detail threshold reached |

**Provenance:** recorded in the repository's prior `INVESTIGATION.md` at commit `0ae8434` (investigation dated 2026-11-26). The exact collection dates/window are not restated there; the diagnostic's fixed window in code is `2026-11-07T00:00Z`–`2026-11-13T00:00Z`. B1 did not call Render and cannot confirm that the recorded numbers came from exactly that window.

### 12.3 What this evidence does and does not establish

It **does** establish, for that window, that service-initiated non-HTTP-serving traffic dominated by roughly three orders of magnitude over HTTP-serving traffic.

It **does not** establish:
- which subsystem produced the NAT bytes (PostgREST? Telegram MTProto? AI? media?);
- whether the split was stable across days/months (368 missing hours weaken any monthly inference);
- whether `nat` means what the prior investigation inferred;
- that the current deployment still looks the same.

### 12.4 Reconciliation gap

`egress_attribution` can compute a residual (`platform total − measured bodies − measured inbound`) only in log narrative; it cannot attribute the residual. The governor compares its own **reserved payload** ledger with Render's aggregate for policy, not for attribution. The two use different definitions (declared payload vs platform wire bytes) and must never be equated.

---

## 13. Evidence-based ranking

### 13.1 The honest answer

**No subsystem can be ranked as the largest outbound-byte consumer from current evidence.** The platform aggregate is the only measured egress; the application counters are body-only and opt-in; no counter labels traffic by subsystem at the wire level. Any “largest” claim would be invented.

### 13.2 What can be stated with evidence

| Statement | Label | Basis |
|---|---|---|
| In the recorded window, NAT/service-initiated traffic was ≈99.8% and HTTP serving ≈0.2% of platform points | MEASURED (historical, not re-measured) | Prior recording at `0ae8434` |
| Measured application request bodies were ≈7–9 KB/5 min, ≤≈1.4% of the platform total if sustained | MEASURED + ESTIMATED ratio | Same recording; 30-day arithmetic |
| ≥≈98.6% of the platform total is not explained by measured application bodies and includes headers, TLS/TCP/MTProto framing, unhooked Telegram traffic, and other paths | ESTIMATED (residual) | Subtraction; the decomposition is UNKNOWN |
| The per-message `list_event_tasks` GET scales one-for-one with new message events reaching the handler (both directions) | VERIFIED path; volume UNKNOWN | `task_event_dispatcher.py:164` |
| Fixed background traffic is at least ≈4,320 PostgREST (scheduler) + 288 Render + 288–1,152 PostgREST (policy) + 1,440 Telegram keepalive per day, plus other loops | ESTIMATED arithmetic | §9.1 |
| An open dashboard tab adds ≈11,520 PostgREST + 8,640 HTTP responses per day | ESTIMATED arithmetic | `App.tsx:84` |
| Telegram media upload has the highest per-operation egress ceiling (up to 500 MiB/file; 10-member album), followed by Gemini STT (20 MiB payload, repeated across chunks/passes/attempts) and appearance Storage (25 MiB) | VERIFIED bounds; actual volume UNKNOWN | §10.1 |
| AI requests carry the tool contract twice and re-send it on every round/retry/fallback | VERIFIED duplication; byte size UNKNOWN | `dispatcher.py:442`, `:548-567` |
| No existing counter distinguishes background from interactive traffic, retries from first attempts, or fallbacks from primary calls | VERIFIED omission | §8 |
| The web dashboard is the only material service→client response path per request, but measured HTTP serving was ≈0.2% in the recorded window | VERIFIED path + MEASURED historical | `web/app.py`; prior recording |

### 13.3 Ranked hypotheses for B2/B3 to test (not conclusions)

| Rank | Hypothesis | Why it is plausible | What would confirm/refute it |
|---|---|---|---|
| 1 | Per-request HTTP/MTProto overhead on many small requests dominates NAT bytes | Recorded bodies are ≤1.4% of the total; most requests have little/no body | Header+frame byte counters per category; persistence across restarts; reconcile with Render |
| 2 | Per-message PostgREST event query is a major operation-count contributor | Only per-message path; consistent with the recorded 7.7–8.7 ops/s if message volume was high | Counter split by trigger + message volume |
| 3 | Telegram media uploads dominate when they occur | Highest per-operation ceilings by far | Per-label upload bytes over a month; count of large saves |
| 4 | AI/STT media payloads matter when used | 8–20 MiB per send, multiplied by passes/fallbacks | Per-label provider bytes + attempt counts |
| 5 | Dashboard polling matters when a tab is open | Tens of KB × 2,880 polls/day/tab | HTTP response counter + tab-open time |
| 6 | Governance/Render polling matters | 288+ requests/day, tiny each | Count/bytes per label; likely negligible |
| 7 | Telegram control RPCs matter | 1,440 keepalives + interactions/day, tiny each | RPC count/bytes; likely negligible |

The ranking of hypotheses is **not** a ranking of measured consumption. Ranks 1–2 are the best-supported by the only measured split; ranks 3–4 are supported only by per-operation ceilings.

---

## 14. Estimates and assumptions (explicit)

| # | Estimate/assumption | Method | Confidence |
|---|---|---|---|
| E1 | 8,500 tokens ≈ 34 KB of English text | 4 chars/token, UTF-8 ASCII | Low/medium; tokenizer- and language-dependent; **never used as a byte measurement** |
| E2 | ≈1.9k-token compact tool block | Dispatcher's own source comment | Medium (source-documented, not re-measured) |
| E3 | 30-day body volume ≈60–78 MB from 7–9 KB/5 min | 7,000/5×1,440×30 to 9,000/5×1,440×30 | High arithmetic; assumes stationarity |
| E4 | Body share ≤≈1.4% of 5.56 GB | E3 ÷ 5,559,025,983 | High arithmetic; depends on the recorded total |
| E5 | Residual ≥≈98.6% is non-body/unmeasured | 100% − E4 | High arithmetic; **composition unknown** |
| E6 | Operation rate 7.7–8.7/s | 2,300–2,600 ÷ 300 s | High arithmetic |
| E7 | Idle scheduler 4,320 PostgREST/day | 3 × 1,440 | High if awake and idle |
| E8 | Policy refresh 288 Render + 288–1,152 PostgREST/day | 86,400/300; 1 or 4 requests per refresh | Medium; depends on effective vs floor |
| E9 | Dashboard 11,520 PostgREST + 8,640 HTTP/day/tab | 4 and 3 per 30 s × 2,880 | High arithmetic; depends on open tab |
| E10 | Base64 expansion 4/3 for Gemini inline media | Encoding property | High |
| E11 | MTProto/header overhead is a large share of NAT | Inference from E4/E5 | **Hypothesis only** |
| E12 | `nat` = service-initiated outbound | Prior investigation's inference | **UNKNOWN** platform semantics |
| E13 | ≈250–280 wire bytes per request if the recorded operation rate were sustained for a month | Prior investigation: 5.56 GB ÷ ≈20–22 M requests | Low/medium; prior arithmetic, not re-derived; duty cycle unknown |

No estimate is used to claim a byte saving, and no optimization is approved on the basis of an estimate.

---

## 15. Unknowns and measurement gaps

| Question B1 was asked | Answerable now? | Exact gap |
|---|---|---|
| Which subsystem contributes the most outbound bytes? | **No** | No per-subsystem wire counter; platform is aggregate only; attribution is body-only/opt-in |
| Which operation types contribute most? | **Partial** | Labels exist for hooked paths but only bodies, only when enabled; no bytes for RPCs/frames/headers |
| Request payload vs response payload? | **Partial** | Outbound bodies vs inbound bodies are tracked; **service→client responses are not**; headers are not |
| Media upload vs download? | **Partial** | Telegram upload/download payloads tracked when enabled; provider media bodies tracked; storage downloads/RPC frames are not |
| How much is repeated or redundant? | **No** | No content hash, dedupe flag or repeat dimension |
| How much comes from retries? | **No** | HTTP retries are separate ops without a retry flag; Telegram restart bytes are deliberately not double-counted; no retry byte total |
| How much from provider fallback? | **No** | Fallback metadata exists per response, but no byte/attempt aggregation by fallback |
| How much is background/scheduled? | **No** | No trigger-source dimension |
| What is measured vs estimated? | **Yes** | Body bytes are exact-or-unmeasured; AI chars/tokens are proxies; platform is external; this document labels the rest |
| Does subsystem attribution reconcile with Render? | **No** | Only a subtraction in log narrative; no category totals persisted, no header/frame accounting |

**Minimum instrumentation justified by these gaps** (planning only; B1 implements none):

1. Header + request-line byte counting on the existing HTTP hooks (HTTP/1.1 only; no TLS/TCP claim).
2. A server-response byte counter for `web/app.py` (middleware around responses).
3. Telegram RPC operation counting and, if feasible without destabilizing Telethon, MTProto frame byte totals.
4. Persist per-category daily/monthly totals (the existing attribution month counters are process-local; the governor persists only a total).
5. Trigger-source labels: `interactive`, `background`, `scheduled`, `retry`, `fallback`.
6. Per-attempt AI counters that separate the compact tool block, native tools, history and output, and count each fallback/retry.
7. Storage download counting (currently absent) if Storage downloads matter.
8. Reconciliation report that subtracts measured categories from Render's daily delta and states the residual, never treating it as attributed.

These are the requirements B2 must evaluate; they are not implemented and not approved by B1.

---

## 16. Potential optimization candidates (identified, not implemented or approved)

The current `ROADMAP.md` B1 entry says B1 itself proposes no optimization. The list below is therefore **identification for B3/B4 gatekeeping**, not a proposal, approval or recommendation. Each candidate requires the evidence in the last column before it can be considered.

| # | Candidate (not implemented) | Evidence it would need | Why it is not approved now |
|---|---|---|---|
| C1 | Send only one representation of the tool contract (native **or** compact text) | Provider behavior/quality with each form; byte size of the native array; fallback compatibility | Duplication is verified, but the byte impact and model-quality risk are not measured |
| C2 | Cache/short-circuit the per-message `list_event_tasks` GET when the owner has no event tasks | Event-task prevalence; cache invalidation correctness; measured request volume | Request count is verified only as a path; production share is unknown |
| C3 | Reduce dashboard polling (e.g. 60 s), use ETag/conditional requests, select explicit fields, enable compression | Tab-open time; response sizes; HTTP share (≈0.2% recorded); UX freshness requirement | HTTP serving was ≈0.2% of the recorded egress; low ceiling |
| C4 | Deduplicate Telegram uploads by source file identity / reuse where the platform allows | Actual upload volume; reuse rate; Saved-Messages semantics | Per-operation ceiling is high, but no measured volume; correctness risk |
| C5 | Cache OCR/STT transcripts by file identity; avoid repeated passes; downscale OCR images before sending | Volume by label; accuracy impact; cache invalidation | Repeated sends are bounded but unmeasured; quality trade-offs |
| C6 | Slow the Render policy refresh (still inside the 3 h trust window) or refresh only before a governed action | Policy freshness requirement; measured request cost | Request count is small; bandwidth impact likely negligible |
| C7 | Batch/debounce anti-edit archive writes | Feature usage (default off); row sizes; correctness of delete-on-edit | Feature is off by default; no measured traffic |
| C8 | Compress JSON/static web responses | HTTP response share; client compatibility | HTTP was ≈0.2% of recorded egress |
| C9 | Coalesce Telegram callback acknowledgements/panel edits | Interaction rate; UX impact | Tiny per operation; no evidence of material volume |

No candidate is a “bandwidth saving” until B2/B3 measure it. B1 claims none.

---

## 17. Dependencies and risks

### Dependencies for the next stages

- **B2 instrumentation** depends on an approved change to production code/config (not this phase), the existing `httpx` hook points, `web/app.py` middleware, and a decision on persisting per-category counters.
- **Platform reconciliation** depends on a Render API key/service ID and the `trafficSource` semantics; the key is not in `render.yaml` and production configuration is unknown.
- **Measurement window** depends on Render's 30-day lookback and hourly completeness (the recorded diagnostic had 368 missing hours).
- **B3 ranking** depends on B2 data being labelled by subsystem, direction and trigger; otherwise it would repeat B1's conclusion.

### Risks

| Risk | Impact | Mitigation direction (not implemented) |
|---|---|---|
| Measuring headers/frames adds its own egress/log volume | Small but non-zero; could perturb the baseline | Aggregate counters, bounded cadence, no per-request logging |
| MTProto instrumentation could destabilize Telethon | Availability risk | Prefer RPC counts first; frame accounting only if a stable seam exists |
| Process-local counters reset on deploy/restart | Month-to-date misread | Persist per-category totals; state restart time |
| Render metric semantics/window gaps | Wrong totals or false precision | Keep missing-hours/partial flags; reconcile daily deltas, not a single monthly sum |
| Governor ledger is declared payload, not wire | Cannot be used as attribution | Keep the two definitions separate in every report |
| Any cadence change alters behavior | Prohibited in B1; UX/correctness risk later | B4 only, with explicit approval and tests |
| AI tool-representation change alters model behavior | Quality/regression risk | A/B evidence; provider compatibility tests |
| Media dedupe changes Saved Messages semantics | Correctness risk | Prove platform behavior before considering |
| Historical numbers are stale | Misleading if treated as current | Label as recorded/not re-measured; re-baseline in B3 |

---

## 18. Recommended next stage

**B2 — Egress measurement and attribution instrumentation** (per `ROADMAP.md`), conditional on this investigation's findings.

B2 should determine, before writing code, whether the existing counters can be extended minimally rather than duplicated. The verified gaps in §15 justify only these measurement additions, in priority order:

1. **Header/request-line bytes** on the existing HTTP attribution hooks, plus **server-response bytes** for web clients. This is the cheapest way to test the leading hypothesis (headers/framing dominate the residual) without touching Telegram internals.
2. **Persist per-category totals** (the existing month counters are process-local; governor state is a single total).
3. **Trigger and outcome dimensions**: interactive/background/scheduled, first attempt/retry/fallback, success/failure. Without these, B3 cannot answer the roadmap's questions about retries/fallbacks/background.
4. **Telegram RPC operation counts** and, only if stable, MTProto frame bytes; helper-bot traffic; Storage downloads.
5. **AI per-attempt breakdown**: compact tool block, native tools, history, output; count each provider/model attempt separately.
6. **Reconciliation**: compare measured category totals to Render's daily delta and publish the residual explicitly, with coverage/missing-hours.

**Acceptance criteria for B2:** a defined production window where every category's measured request/response/upload/download/header bytes are persisted, restart-safe, labelled by trigger/outcome, and reconciled to Render within a stated residual; no private content, credentials or unbounded logs; no cadence/feature change.

If the owner cannot authorize a production instrumentation window, B3 cannot produce a trustworthy byte ranking and should say so rather than rank on request counts.

---

## 19. Explicit statement: B1 implemented nothing

B1 **did not**:

- modify production code or add instrumentation;
- modify tests or add tests;
- change dependencies;
- change runtime configuration or environment variables;
- change feature behavior, scheduling, polling or task semantics;
- disable, throttle, pause or remove functionality;
- execute SQL or modify Supabase;
- deploy;
- conduct live traffic experiments or call Render/Supabase/Telegram/providers;
- perform any optimization.

Only `INVESTIGATION.md` and `IMPLEMENTATION_REPORT.md` were replaced. `ROADMAP.md`, `DATABASE_ARCHITECTURE.md`, all source, tests, dependencies, configuration and database assets are untouched.

No bandwidth saving is claimed. No subsystem is claimed to be the largest egress consumer. The project is not claimed to be optimized.

---

## Appendix A — Primary source anchors

| Topic | File / symbol / line |
|---|---|
| Attribution flag/categories/hooks | `backend/observability/egress_attribution.py:69-150`, `:690-800`; tests `tests/test_egress_attribution.py` |
| Upload tracker semantics | `backend/observability/egress_attribution.py:615-688` |
| PostgREST transport/hooks | `backend/db/transport.py:52-108` |
| DB pool/timeouts/no-retry | `backend/db/client.py` (`_DB_TIMEOUT`, `_DB_HTTP_TIMEOUT`, worker pool) |
| Governor limits/reservation | `backend/services/outbound_bandwidth_service.py:57-65`, `:922-1075`, `:1104+` |
| Render aggregate reader | `backend/services/render_bandwidth_service.py:129-182` |
| Source diagnostic | `backend/services/render_bandwidth_sources_diagnostic.py:36-38`, `:454-480`, `:539` |
| Scheduler wake queries | `backend/ai/task_scheduler.py:23-25`, `:38`, `:412-430` |
| Event-task per message | `backend/ai/task_event_dispatcher.py:33`, `:164-165` |
| Reply-gated answers | `backend/ai/task_answers.py:113-128` |
| Heartbeat refresh/diagnostic | `backend/runtime/heartbeat.py:186-205` |
| Keepalive | `backend/runtime/keepalive.py:28-32` |
| Telegram client retries | `backend/bot/client.py:41-44` |
| Media bounds | `backend/services/media_service.py:213`, `:246`, `:283`, `:1457` |
| Gemini STT attempts/passes/inline | `backend/services/gemini_media_engine.py:311`, `:329`, `:345`, `:704`, `:978` |
| STT/TTS fallback bounds | `backend/services/stt_fallback.py:135-144`; `backend/services/tts_fallback.py:99-105`; `backend/services/tts_service.py:82-95` |
| Deep Save/album/rename | `backend/services/save_service.py:672`, `:1537-1540`, `:1612`, `:1678`, `:1845-1892`, `:1969`; `backend/services/retrieve_service.py:1390-1405` |
| Appearance Storage/image | `backend/services/appearance_service.py:109`, `:137-143`, `:1082-1096` |
| Anti-edit defaults/dead media path | `backend/services/anti_edit_delete_service.py:101`, `:115`, `:204-208`, `:1603`, `:1625-1644` |
| AI routing/retries | `backend/ai/providers/manager/manager.py:66`, `:134-300` |
| Tool rounds/tools payload | `backend/ai/engine/dispatcher.py:72`, `:415-442`, `:548-567`, `:624`, `:1490`, `:2231` |
| Tool registry count | `backend/ai/tools/registry.py:200+` (58 `registry.register` calls) |
| Prompt budgets/tool-contract caveat | `backend/ai/prompt/budget.py:20-45` |
| Prompt tool block | `backend/ai/prompt/builder.py:152-165`, `:360-379` |
| Dashboard polling | `src/App.tsx:66-70`, `:84`; `backend/db/client.py:1762`, `:1985` |
| Web endpoints/static/no gzip | `backend/web/app.py:315-385` |
| Historical production observation | `git show 0ae8434:INVESTIGATION.md` (recorded 2026-11-26; not re-measured) |

## Appendix B — Validation and change record

- `git diff --check`: clean.
- Full diff reviewed: only `INVESTIGATION.md` and `IMPLEMENTATION_REPORT.md` changed.
- `git status`: only the pre-existing untracked `tests/test_runtime_session_terminal.py` remains after the documentation change (and the two docs before commit).
- Confirmations: `ROADMAP.md` untouched; no `.py`, test, dependency, config, migration or SQL file changed; no environment change; no deployment; no live service call.
- Tests were **not** run: this is an investigation-only phase and no code changed.
