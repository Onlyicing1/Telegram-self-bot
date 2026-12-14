# Implementation Report — Chat-scoped conversation history and reply context (2026-12-13)

**Status:** IMPLEMENTED · TESTED OFFLINE · NOT LIVE VERIFIED.

No live Telegram, Supabase, provider or Render request was made from this
workspace. The tests use in-process fakes.

## Root causes (source-verified)

- `backend/bot/handlers/ai_unified.py` built one session id for every chat:
  `owner-<owner_id>`. `ConversationRegistry` was keyed by owner only, so two
  Telegram chats of the same owner shared one history in RAM and in
  `ai_messages`.
- `ReplyResolver` keyed only by Telegram `message_id`. Telegram ids are unique
  only inside one chat, so the same id in another chat could resolve to the
  wrong AI content.
- A reply to a non-AI message carried only a 200-character preview, and the
  replied-to message's own parent was never read.

## Reply-chain extension (same day, follow-up)

- **Recursive reply chain**: a reply to a NON-AI message now follows that
  message's `reply_to` chain in the SAME chat and hands the model up to 15
  messages total, the replied-to message included. Reads are one bounded
  `get_messages(chat_id, ids=<id>)` per hop — never a history scan — with a
  3 s per-hop timeout inside a 6 s whole-walk deadline. The walk stops at no
  parent, the 15-message limit, an unavailable message, a hop whose message
  belongs to another chat or another id, a repeated/cyclic id, a failed read,
  or the deadline.
- **Order**: `ReplyContext.reply_chain` is oldest → newest. The prompt renders
  `[Reply Chain]` before `[Reply Context]`, so the whole sequence reads
  chronologically end to end. The nearest ancestor still fills
  `parent_message_id` / `parent_media_type` / `parent_text_preview` /
  `parent_timestamp`, so every existing caller keeps working; a context built
  with only those fields still renders `[Parent Message]`.
- **Bounds**: the replied-to text keeps its existing 2000-character limit.
  Each ancestor text is bounded to 700 characters and the whole chain to 7000
  characters; when the chain is longer, the OLDEST ancestors are dropped
  first, because the nearest messages are what the reply was answering.
- **Isolation**: every hop is read with the request's own `chat_id`; a
  message whose `chat_id` differs is not attached, and a returned message
  whose id differs from the requested id stops the walk. The whole chain is
  excluded from the surrounding Telegram window, so nothing is rendered
  twice. Media Analysis and Saved Items still resolve at zero Telegram
  context — no chain field is read by either.
- **Audit**: every `ConversationManager` / registry call site was inspected.
  The dispatcher passes `int(request.chat_id or 0)` to session create, restore,
  user/assistant/tool writes and `get_history`; the confirmation path uses
  `request.chat_id`. `chat_id=0` remains only for the owner-level persisted
  config sync (`apply_persisted_config` → `create_session(owner_id)` /
  `set_provider(owner_id, ...)`), which is not a Telegram conversation.

## Change

- **Session identity**: `_execute_ai` uses the stable id
  `owner-<owner_id>-chat-<chat_id>` (`_conversation_session_id`). The runtime
  registry keys on `(owner_id, chat_id)`, and `RuntimeSession` carries
  `chat_id`. Manager methods take `chat_id=0` by default, so owner-level
  callers still work and can never be mistaken for a Telegram chat.
  The dispatcher passes `request.chat_id` to every conversation call: create,
  restore, user/assistant/tool messages, and `get_history`.
- **Reply resolver**: the map key is `(chat_id, message_id)`; `register` takes
  `chat_id` and `resolve` requires it. All call sites pass the real chat:
  activation sniff, reply-context extraction, and the per-message Details
  panel.
- **Reply context**: `text_preview` now carries the actual replied-to text
  bounded to 2000 characters instead of a 200-character snippet. For a NON-AI
  reply, the reply chain is read and bounded as described above (initially one
  parent hop, extended to the recursive chain). The replied-to message and its
  whole chain are excluded from the surrounding Telegram window so nothing is
  rendered twice. A failed hop degrades to the chain read so far; the reply
  itself still works.
- **Legacy history**: rows under `owner-<id>` have no chat attribution. They
  are retained untouched in the database and never restored into any chat
  session (restoring them would misattribute other chats' messages). A bounded
  probe logs `AI_HISTORY_LEGACY_RETAINED` so the state is not silent.
- Unchanged: the newest-50 restoration order, message roles/content/token
  counts, media analysis and Saved Items isolation (no Telegram context is
  added anywhere), provider routing, Exa, tasks, and the Supabase schema.

## Tests

- New `tests/test_ai_chat_scoped_history.py` (10 tests): two chats of one
  owner never share history; the handler id is stable and chat-scoped; the
  same message id resolves independently per chat and never across chats; a
  non-AI reply carries 500 characters unclipped; the parent chain is read in
  order; an AI-message reply makes no parent fetch; a failed parent fetch
  degrades safely; legacy owner-wide history is retained and not restored
  (warning logged); per-chat restore keeps the newest 50 in chronological
  order.
- New `tests/test_ai_reply_chain.py` (14 tests): multi-level chain order; the
  15-message total limit; missing parent; cycle and self-reference; a hop in
  another chat; a failed hop keeps the partial chain; no parent means no read;
  an AI reply never walks a chain; per-ancestor and whole-chain text bounds
  keep the nearest ancestors; the prompt renders the chain oldest first before
  the replied-to message and keeps the single-parent fallback.
- Updated `tests/test_09_reply_to_ai.py` (register with `chat_id=123`) and
  `tests/test_context_architecture.py` (tool-result writes and session lookup
  now use the request's chat scope).

## Migration behavior

No schema change and no data migration. New messages are written under the
chat-scoped session id. Old `owner-<id>` rows remain exactly where they are:
they are not deleted, copied, or attributed to a chat.

## Limitations

- Chat-scoped history starts empty for every chat at the first request after
  this change: pre-change context is retained in the database but not
  restored, because it has no chat information.
- The 50-message window still bounds restoration.
- `apply_persisted_config` still creates an owner-level (`chat_id=0`) session
  for provider/model sync; it holds no Telegram conversation.
- The reply chain is a live Telegram read, bounded to one read per hop, a 3 s
  hop timeout and a 6 s whole-walk deadline, and was exercised only against a
  fake client. A very long chain can therefore cost up to 14 sequential RPCs
  (about 6 s worst case) before the reply is answered.

---

# Implementation Report — Conversation history restores the newest messages (2026-12-13)

**Status:** IMPLEMENTED · TESTED OFFLINE · NOT LIVE VERIFIED.

No live Supabase, Telegram, Exa or Render request was made from this
workspace. The tests use an in-process fake database.

## Root cause (source-verified)

`backend/ai/persistence.py::_get_messages_sync` ordered `ai_messages` by
`created_at` **ascending** and then applied `limit`. `ConversationManager`
(`backend/ai/runtime/manager.py::restore_history`) calls it with `limit=50`
whenever a session is rebuilt – on process restart and, more often, after the
30-minute idle reap. The bounded ascending read therefore returned the
**first** 50 messages a session ever wrote. Recent turns were never restored,
which matches the reported loss of conversational context.

## Change

- `_get_messages_sync` now queries the newest page
  (`.order("created_at", desc=True).limit(limit)`) and reverses the returned
  page (`list(reversed(...))`). Callers keep receiving chronological order;
  only which page is bounded changed.
- `get_messages` and `restore_history` docstrings state the newest-window
  contract.
- Unchanged: message roles, content, token counts, session identity, the
  `limit=50` call site, the Supabase-or-fallback behavior, every schema, and
  the media/Saved Items isolation boundaries.

## Tests

New `tests/test_ai_history_restore.py` (6 tests): the query requests the
newest page and returns it oldest first; `get_messages` returns the newest 50
of 120 in chronological order; a short history is returned whole; an empty
session returns nothing; `restore_history` restores the newest 50 with roles,
content and token counts preserved; another session's rows never leak in.

## Limitations

- The read is still one bounded page of 50; a conversation longer than that
  still loses messages older than the window.
- Messages still live in one `owner-<id>` session shared by every chat, so the
  restored window can contain turns from another chat. That scope was
  deliberately out of scope here.
- Restored `HistoryItem`s do not carry the stored `created_at` into the item
  (the row value is only used for ordering). This is unchanged behavior.
- The database path was exercised against a fake client, not live Supabase.

---

# Implementation Report — AI web search restored on Exa (2026-12-13)

**Status:** IMPLEMENTED · TESTED OFFLINE · NOT LIVE VERIFIED.

No live Exa, Telegram, Supabase or Render request was made from this
workspace, and Render was not deployed or restarted. Every provider test
below uses a scripted HTTP client, so no result claims a real search answer.

## Previous provider and root cause (source-verified)

The previous search backend was **You.com** (`backend/ai/providers/you_search.py`,
provider name `you`, `POST https://ydc-index.io/v1/search`, header
`X-API-Key`, env `YDC_API_KEY`).

`YouSearchProvider.search()` handled 401/403, 422, 429 and 5xx but had **no
402 branch**. An HTTP 402 (payment required / credits exhausted) fell through
to `unexpected HTTP 402` and was classified `failure_type="request"`. The
manager's `_apply_failure` treats `request` as a permanent config error that
is "not cooled down", and it does not disable the provider — so the same
billing-failing provider stayed available and every `web_search` call spent
another request on it. There was no other search provider to fall back to.

## Implementation

- **`backend/ai/providers/exa_search.py`** (new) — `ExaSearchProvider`,
  `PROVIDER_NAME="exa"`, `CAPABILITY_KIND="web_search"`. Calls the official
  REST endpoint `POST https://api.exa.ai/search` with the `x-api-key` header,
  `type="auto"`, `numResults` (1–100, default 10) and bounded
  `contents.highlights` (`highlightsPerUrl=2`, `numSentences=2`).
  `includeDomains` is cleaned and capped at 20; `freshness` maps to
  `startPublishedDate`. The Contents endpoint is not used — the existing tool
  contract never fetches a specific page.
- **Normalization** keeps the existing result contract exactly:
  `kind/title/url/description/snippets/page_age`. Exa `highlights` become the
  description plus at most 2 snippets, each clipped to 400 characters;
  `publishedDate` becomes `page_age`; unknown fields are dropped. Metadata
  carries `latency` and `request_id` only.
- **Failure categories are distinct**: 400 `request`, 401/403 `auth`,
  402 `billing`, 429 `rate_limited` (+ `retry_after` only when present),
  timeout `timeout`, connection `network`, 5xx `server`, bad JSON `malformed`,
  missing key `auth` with no network call.
- **Permanent failures are never repeated.** 402/401/403 are latched in the
  adapter (one HTTP request total, even for direct calls) and `billing` was
  added to `AUTH_FAILURES` in `backend/ai/providers/manager/health.py`, so the
  existing health tracker disables the provider. No new router, retry loop,
  executor or scheduler was added; retry/cooldown ownership stays with
  `ProviderManager`.
- **Registration**: `backend/ai/providers/factory.py` (`exa` → `EXA_API_KEY`),
  `backend/ai/providers/base/defaults.py` (`https://api.exa.ai`, timeout 20,
  retry_count 1), `backend/ai/discovery.py` (status panel). The failing You.com
  adapter, its defaults, factory map and discovery entry were **removed**; it
  is never called again. `ICON_P_YOU` was renamed to `ICON_P_EXA`.
- Unchanged: the `web_search` tool schema (`query`, `count`, `freshness`,
  `include_domains`), `backend/ai/tools/websearch.py`,
  `backend/services/web_search_service.py` formatting, Task #22, the model
  `ProviderManager` fallback rules, Supabase and Render.

## Tests

New `tests/test_52_exa_search.py` (27 tests): factory/discovery registration
and key absence; endpoint, headers and bounded payload; normalization of
title/URL/highlights/publication date; 400/401/402/403/429/5xx, timeout and
network; empty, junk and malformed responses; content/result bounds; missing
key and empty query without a network call; one-request latch for 402/401;
manager disables on billing and does not call the provider again; success and
rate-limit health behavior; secret-free logs; unchanged tool schema, argument
forwarding, formatting and `top_title`/`top_url` projection.

Focused: `tests/test_52_exa_search.py` **27 passed**. Full suite:
**8453 passed, 27 skipped, 0 failed** (164 s). `py_compile` OK for every
changed Python file; `git diff --check` clean.

## Required environment variable

`EXA_API_KEY` — set it on the host to register the search capability. When it
is empty the provider is not registered and `web_search` reports that search
is unavailable; no secret is logged.

## Remaining limitations

- Not live-verified: no Exa account call was made here, so real credits,
  quotas and response latency are unmeasured. A 402 is proven only from
  scripted responses.
- A latched billing/auth failure stays disabled for the process lifetime
  (matching existing auth semantics). After topping up credits or changing the
  key, restart the process to re-enable search.
- Exa results are mapped as `kind="web"`; the provider does not invent a news
  category. Live excerpts come from Exa highlights, so a page without usable
  highlights can return title/URL only.

---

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

Focused group: 233 passed (`provider_fallback_traffic`,
`dynamic_model_fallback`, `23_provider_mesh`, `ai_fallback_logging`,
`provider_tool_boundary`, `provider_structured_output`, `17_providers`,
`model_candidate_pool`, `task_model_routing`, `taskloom_model_routing`,
`02_ai_flow`, `06_failure_simulation`, `10_tool_calls`).

Full suite on the merged tree (`30fb478` + this change):
**8466 passed, 27 skipped, 0 failed**.

`AGENTS.md` §9 records the per-model evidence rules. The branch was merged
with `origin/main` `30fb478` before delivery; nothing was rebased or
force-pushed.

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

# Implementation Report — Outbound Bandwidth Optimizations (Batch 1)

**Date:** 2026-12-12

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), branch `main`

**Baseline commit:** `738cf8d01ef3c738bba6dab30de9b084bf4541c3`

**Status:** implemented, measured offline, reviewed, tested and pushed. No
Supabase SQL, schema change, migration, Render change, environment-variable
change or live Telegram/provider action was made. No optimization outside this
batch was started.

---

## 1. Scope of the batch

Six outbound-traffic paths plus one correction found by the review:

1. Scheduler wake economy (`next_run_hint` skips the due-task query).
2. Profile engine lifecycle (a stopped engine stops reading its state).
3. Dashboard log polling (logs are fetched only while the Logs view is open).
4. Event-task empty cache TTL (30 s → 300 s, write-through invalidated).
5. Gemini 429 without `Retry-After` (no guessed retry window).
6. Task model-routing validation (definition-time only).
7. **Correction:** the scheduler read regression on an idle wake.

All changes are local to the paths below. No second scheduler, executor,
repository, cache or supervisor was added.

---

## 2. Exact files changed

| File | Change |
|---|---|
| `backend/ai/task_scheduler.py` | Wake hint reuse and correction; `_run_due_sweeps` now returns `(processed, progressed)`; one `_next_hint()` helper; `_wake_hint_known` flag. |
| `backend/ai/database/task_repository.py` | `_EVENT_EMPTY_CACHE_TTL_SECONDS` 30 → 300 s; both `next_run_hint` implementations now include a boundary that is already due (the hint can never hide overdue work). |
| `backend/profile/engine.py` | `stop_cron` unregisters the shared scheduler updater and clears `_registered`. |
| `backend/ai/providers/gemini.py` | `_retry_after_seconds` returns `int \| None`; `retry_after` metadata is present only when Gemini actually sent the header. |
| `backend/ai/task_model_routing.py` | `normalize_routing` refuses "fallback on with no alternate" at definition time (`require_catalog=True` only). |
| `src/App.tsx` | `loadOverview` / `loadLogs` split; the logs effect returns early unless `tab === 'logs'`; `refresh` reloads logs only on the Logs tab. |
| `tests/test_task_scheduler_next_hint.py` | **New.** Hint contract + read-count tests for all three wake types. |
| `tests/test_dashboard_log_polling.py` | **New.** Source guard on `src/App.tsx` (not a browser test). |
| `tests/test_profile_scheduler_inactive.py` | **New.** A stopped engine is unregistered; an active one keeps working. |
| `tests/test_gemini_rate_limit_no_header.py` | **New.** One 429 without a header issues exactly one request. |
| `tests/test_task_event_negative_cache.py` | TTL-agnostic boundary assertion (imports the real TTL). |
| `tests/test_task_routing_snapshot.py` | Stored empty-fallback route stays readable; the same shape is refused for a new write. |
| `tests/test_taskloom_model_routing.py` | New rejection, legacy-read, and wizard tests. |
| `IMPLEMENTATION_REPORT.md` | This report (replaced). |

---

## 3. Scheduler read counts (measured)

Measured with a counting in-memory repository (`list_due_retry_occurrences`,
`next_run_hint`, `list_due_tasks` each counted), one `run_once(now)` plus the
`_sleep_seconds()` that follows it, exactly as `run()` calls them. "Before" is
the file at baseline commit `738cf8d` executed in the same probe process;
"after" is the working tree. Nothing here is assumed.

| Wake type | Before | After | Detail (retries / hint / due) |
|---|---:|---:|---|
| Future boundary | 3 | **2** | 1 / 1 / 0 |
| No active scheduled task (idle) | 3 | **3** | 1 / 1 / 1 |
| Due task | 4 | **5** | 1 / 2 / 2 |

Probe output:

```text
future  before=3 {'retries': 1, 'hint': 1, 'due': 1}  after=2 {'retries': 1, 'hint': 1, 'due': 0} processed=0 sleep=60
idle    before=3 {'retries': 1, 'hint': 1, 'due': 1}  after=3 {'retries': 1, 'hint': 1, 'due': 1} processed=0 sleep=60
due     before=4 {'retries': 1, 'hint': 1, 'due': 2}  after=5 {'retries': 1, 'hint': 2, 'due': 2} processed=1 sleep=60
```

### 3.1 What the correction fixed

The batch version read the hint at the start of `run_once` and again inside
`_sleep_seconds` on every wake that did not skip its due query. That made an
idle wake cost 4 reads (review measurement) instead of 3. The correction:

- `_run_due_sweeps` returns `(processed, progressed)`; `progressed` is true only
  when at least one task boundary actually advanced.
- If nothing advanced, `run_once` hands the pre-sweep hint to the sleep, so the
  sleep makes no second read. `_wake_hint_known` distinguishes "this wake proved
  there is no hint" from "no hint stored", so an idle wake (hint `None`) also
  costs one read instead of two.
- If the sweep advanced a boundary, the old hint is stale by construction. The
  sweep had to skip its due query on the strength of that hint, and a fresh
  read is the only way to know the new nearest boundary, so that path keeps one
  re-read. This is why a due wake is 5, not 4: the alternative — sleeping the
  fixed 60 s poll — would delay a boundary that lands a few seconds later, and
  reusing the old (already-due) hint would do the same. Correctness wins over
  one extra read on a wake that only happens at a boundary.

### 3.2 Semantics preserved

- Retry processing still runs first, before the hint, on every wake.
- The hint query and `list_due_tasks` share `status = "active"`, and both
  repositories' hints now include a boundary that is already due, so a future
  hint can never hide overdue work.
- A `TypeError` (naive hint) falls through to the due sweep.
- A hint failure returns `None`, which also falls through to the due sweep.
- The sleep stays capped at `WAKE_INTERVAL_SECONDS` (60 s) and floored at
  `MIN_WAKE_SECONDS`; a non-positive delta returns the poll ceiling.
- Stale-version rows cannot loop: the sweep stops when nothing advanced.

---

## 4. Other implementation changes

### 4.1 Event-task empty cache

`_EVENT_EMPTY_CACHE_TTL_SECONDS` is now 300 s. Correctness does not rest on the
window: every mutation that can change "are there active event tasks" goes
through the repository's `_invalidate_event_tasks` write-through
(`create_task`, `update_task`, `delete_task` — durable and fallback paths, only
on a real change), there is one process-wide `RepositoryManager` with one
repository, and a degraded store or local-resource cooldown bypasses the cache.
A global generation counter makes a concurrent read lose its cache write, never
keep a stale answer.

### 4.2 Profile engine lifecycle

`ProfileEngine.stop_cron` unregisters its updater from the shared minute
scheduler when it was registered, and clears `_registered`, so a stopped engine
performs no state read while another engine keeps the loop alive. Every restart
path (`bio_service`, `username_service`, `RuntimeSupervisor._resume_*`) goes
through `engine.start_cron`, which registers again. No await sits between the
check and the unregister, so `stop_cron` unregisters at most once.

### 4.3 Dashboard log polling

`/api/logs` is fetched by `loadLogs` only, called from an effect that returns
early unless the Logs tab is active, and by `refresh` only on that tab. The
30-second cadence and the overview poll (`/api/saves`, `/api/bio`) are
unchanged, and the backend `dashboard_reads` gate is untouched.

### 4.4 Gemini 429

A 429 without `Retry-After` now yields `None`, no `retry_after` metadata key,
and a zero-wait decision inside the `ProviderManager`. The manager stays the
only retry/cooldown authority: it applies its own bounded cooldown and moves to
the next candidate instead of resending the same exhausted request. An explicit
header value is still reported unchanged (bounded 0–3600 s). `gemini.py` has no
retry loop and no sleep of its own.

### 4.5 Task model-routing validation

"Fallback on with an empty alternate list" is refused when a definition is
validated (`require_catalog=True`). Every read path passes
`require_catalog=False` — row mapping, execution snapshot, wizard prefill,
manager routing — so a route already stored in that shape still loads and still
executes.

---

## 5. Tests and exact results

| Check | Result |
|---|---|
| Focused suites (scheduler ×3, dashboard polling, profile scheduler, Gemini 429, event cache, routing snapshot, Taskloom routing) | **130 passed** |
| Scheduler-focused run (`test_task_scheduler_next_hint.py`, `test_task_scheduler.py`, `test_task_reliability_repair.py`) | **69 passed** |
| Full suite (`pytest -q`, `PYTHONPATH=.`) | **8,442 passed, 27 skipped, 3 warnings in 175.68 s** |
| `npm run build` | exit 0 (`dist/assets/index-Ckk4AK_w.js` 181.04 kB) |
| `python -m compileall -q backend` | exit 0 |
| `git diff --check` | exit 0 |

New read-count tests in `tests/test_task_scheduler_next_hint.py`:

- `test_a_future_boundary_wake_costs_two_reads` — 1 retry + 1 hint, no due query.
- `test_an_idle_wake_with_no_task_costs_three_reads` — 1 retry + 1 hint + 1 due,
  and the sleep reuses the proven-empty hint.
- `test_a_due_wake_refreshes_the_hint_it_invalidated` — 2 due queries, exactly
  one hint re-read after the boundary moved.

---

## 6. Known limitations and unverified behavior

- **The dashboard was not viewed in a browser.** No backend run with real
  credentials was authorized in this batch. The logs change is verified at
  source level only (`tests/test_dashboard_log_polling.py` pins the
  `src/App.tsx` text, so it is sensitive to formatting). Unverified: the actual
  request count while the tab is closed and reopened.
- **The bandwidth reduction is not measured live.** The read counts in §3 are
  in-process measurements against the real scheduler code. No Render, Supabase
  or Telegram traffic was observed before/after.
- **A due wake costs one read more than the baseline** (5 vs 4), because the
  boundary it served invalidated the hint it used. See §3.1.
- **A stored `fallback: true` with an empty list cannot be re-saved** in that
  shape: editing such a task fails at save until an alternate model is added or
  fallback is turned off. It is readable, executable and recoverable from the
  model page. This is intentional (definition-time validation only).
- **Cosmetic:** the Logs tab badge shows 0 until the tab is first opened.
- **Pre-existing, unchanged:** `profile_scheduler.start_cron` returns early
  while `_task` is set, so a start that lands inside `stop_cron`'s await can
  leave an engine active with no interval. Not touched by this batch.
- `tests/test_profile_scheduler_inactive.py` must import `backend.db.client`
  before the profile package; the circular import
  (`diagnostics → helper → panels → db.client → diagnostics`) is pre-existing.

---

## 7. Files intentionally left untouched

- `backend/web/app.py` and the optional-traffic gates (`dashboard_reads` and the
  rest) — unchanged; the backend can still disable these reads entirely.
- `DATABASE_ARCHITECTURE.md`, `INVESTIGATION.md`, `ROADMAP.md`,
  `supabase/migrations/`, `AGENTS.md` — no schema, migration or policy change.
- `backend/ai/providers/manager/manager.py` — the manager is already the only
  retry authority; no change was needed.
- `package.json`, `package-lock.json`, `backend/requirements.txt` — no
  dependency change.
- Render configuration, environment variables, the Telethon client
  architecture — untouched. No deploy, no Supabase modification.

---

## 8. Delivery

| Item | Value |
|---|---|
| Branch | `main` |
| Implementation commit (code + tests) | `f5cb660242233f6fa3b41e92f50ee235ed2bd115` — `perf: cut redundant outbound reads in scheduler, profile and dashboard` |
| Report commit | The commit that adds this report. It is the tip of `main`; its literal SHA is printed by `git log -1 --format=%H` (a report cannot contain the hash of the commit that carries it, so it is not embedded here). |
| Push | `git push` through the connected GitHub repository to `origin/main` — normal push, no force, no rebase, no history rewrite |
| `origin/main` after push | Equal to local `HEAD` of `main` (the report commit). Verified with `git fetch origin`, `git rev-parse origin/main`, `git rev-parse HEAD` and `git merge-base --is-ancestor HEAD origin/main` (exit 0). |
| Files in the implementation commit | exactly the 13 code/test files listed in §2 — this report is the only file in the report commit |
| Final working tree | clean — no modified, staged or untracked files |

## 9. Telethon traffic instrumentation

Changed files:
- `backend/runtime/telethon_traffic.py` (new)
- `tests/test_telethon_traffic.py` (new)
- `backend/bot/client.py`
- `backend/helper/client.py`
- `backend/runtime/diagnostics.py`
- `IMPLEMENTATION_REPORT.md`

Implementation:
- `backend/bot/client.py` and `backend/helper/client.py` call `telethon_traffic.instrument_client` before connecting.
- `backend/runtime/telethon_traffic.py` wraps each client's existing `_connection` factory. That covers the main sender, exported senders, and CDN connections.
- Each created connection has `Connection.send` and `Connection.recv` wrapped. Separate self and helper outbound/inbound counters are kept.
- Outbound bytes are counted after `Connection.send` accepts a frame into its queue.
- Inbound bytes are counted after `Connection.recv` successfully returns data.
- TCPFull framing headers and TCP/IP/TLS headers are excluded.
- One aggregate `TELETHON_TRAFFIC` line is emitted every 300 seconds by the existing diagnostics loop.
- No payload, message content, ID, session data, or credential is logged.
- No new client, connection, task, listener, scheduler, or update loop is created.

Tests:
- `tests/test_telethon_traffic.py` → **10 passed**.
- `tests/test_telethon_traffic.py tests/test_07_diagnostics.py tests/test_runtime_diagnostics_classification.py tests/test_bandwidth_panel.py` → **67 passed**.
- `py_compile` on every changed Python file and `git diff --check` → exit 0.

Limitations:
- Outbound counts are enqueue-time, not confirmed socket-write time.
- Inbound counts are recv-return time, not confirmed application delivery.
- The known Telethon `set_proxy()` incompatibility remains: replacing `client._connection` with a callable breaks `issubclass(self._connection, TcpMTProxy)`. No `set_proxy` call site exists in the repository.
- Counters are in-memory and reset after each 300-second report.
- No `RENDER_EGRESS` identifier exists; the existing Render bandwidth diagnostics use `OUTBOUND_BANDWIDTH_*`.
- The counters do not match Render-billed egress.

## 10. Telegram surrounding-context window (reconciled onto chat-scoped history)

Changed files:
- `backend/ai/conversation/telegram_context.py`
- `tests/test_telegram_chat_context.py`
- `IMPLEMENTATION_REPORT.md`

Problem: the reader issued exactly `MAX_CONTEXT_MESSAGES` (10) raw rows and
filtered them afterwards. Rows that are never eligible — the AI's own in-place
answers (durable provenance marker), the triggering message, and every id the
request already carries — could fill the whole first page, so the surrounding
block arrived empty or short while ordinary older messages existed.

Fix:
- `_is_eligible()` is the ONE predicate (anchor, excluded ids, cross-chat guard,
  AI provenance). The reader and `build_chat_context()` both use it, so they
  cannot disagree.
- `_read_eligible_window()` pages backwards from the oldest id read so far,
  at most `MAX_READ_PAGES` (3) reads, and stops early on a short page (the chat
  has no more history). The window size, per-message text and total-text bounds
  are unchanged.
- A repeated page-boundary message is dropped by id, so a client that repeats
  the boundary row cannot duplicate a surrounding line.
- The whole read keeps its `FETCH_TIMEOUT_S` (3 s) wall-clock bound. A failure,
  timeout or unusable anchor still yields the empty snapshot, and the AI request
  continues.

Interaction with the newer per-chat change (`0991c8c`): the handler now excludes
the replied-to message, its parent and every ancestor of the reply chain (up to
15 ids), and sessions are per `(owner, chat)`. That makes the starvation worse,
not better, so this fix is still needed and its predicate covers the larger
exclude set. No upstream paging behaviour exists to conflict with.

Tests (`tests/test_telegram_chat_context.py`, 36 tests):
- the original 35 context tests, including the paging, dedupe and cross-chat
  guards;
- new `test_a_reply_chain_outside_the_window_still_yields_messages`: a first
  page that is entirely reply-chain ids still yields the 10 ordinary older
  messages in one extra read, and no excluded id reaches the block.

## 11. AI request latency trace

Changed files:
- `backend/ai/latency.py` (new)
- `backend/bot/handlers/ai_unified.py`
- `backend/ai/engine/dispatcher.py`
- `backend/ai/tools/executor.py`
- `backend/db/client.py`
- `tests/test_ai_latency_instrumentation.py`
- `IMPLEMENTATION_REPORT.md`

What it is: ONE process-wide trace per AI request, keyed by the existing
`ai_diag.new_request_id()`. It uses `time.perf_counter()` (monotonic) end to end
and holds the trace in a `ContextVar`, so `create_task`, `wait_for` and nested
awaits share the same id without passing a parameter. One structured
`AI_LATENCY_TRACE` line is emitted when the request finishes, and a bounded
in-memory deque keeps recent snapshots. Nothing is persisted and no schema
changes.

Stages:
- handler: `telegram_update` (receipt → dispatch), `semaphore_wait`,
  `config_load`, `telegram_context`, `ai_engine`, `telegram_delivery`;
- dispatcher (depth 1 inside `ai_engine`): `ai_history_restore`,
  `context_build`, `prompt_build`, `provider_request` (one per actual call,
  with `call` and `attempt`), `conversation_update`;
- executor: `tool_execution` (one per tool call, with `tool` and outcome);
- database: `run_sync_db` adds its round trip to `db_calls` / `db_ms` in a
  `finally` block, so DB time is part of the measured answer.

Nesting: a `depth` context variable is injected by the module (never by a
caller), printed only when greater than 0, and a closing child records its
parent. Top-level stage durations therefore add up to `total_ms`; nested stages
are part of their parent and must not be added again.

Attribution rules:
- a stage that ran records `ok`, `failed`, `timeout` or `cancelled`;
- a stage that deliberately did not run is recorded as skipped with a short
  reason (`no_engine`, `concurrency_limit`, `task_wizard`, `silent_delete`,
  `provider_failure`, `empty_result`, `timeout`, `no_receipt_marker`,
  `rate_limited`, `confirmation_round_trip`, `media_analysis`);
- a provider retry is a second `provider_request` stage with a higher
  `attempt`, never a longer single stage;
- a tool call that never executed is `tool_execution` with outcome `skipped`
  and a reason (`missing_name`, `malformed_arguments`, `not_found`,
  `confirmation_required`);
- `take_update_at()` consumes the receipt marker once, so a second request
  cannot inherit the first request's start time; a request with no marker
  reports `telegram_update` as skipped, never as a 0 ms stage.

Example line (arithmetic checked by a test that parses this exact line):

```
AI_LATENCY_TRACE id=9f3a1c7d2e40 outcome=success total_ms=1619.8 stage_count=11 dropped=0 skipped=0 provider=gemini model=gemini-2.5-flash provider_calls=2 provider_retries=0 tool_calls=0 db_calls=6 db_ms=48.2 stages=telegram_update:1.8:ok,semaphore_wait:0.3:ok,config_load:12.4:ok,telegram_context:41.6:ok(messages=10),ai_history_restore:26.7:ok(depth=1,count=50),context_build:1.2:ok(depth=1),prompt_build:8.9:ok(depth=1),provider_request:1498.3:ok(depth=1,attempt=1,call=primary),conversation_update:0.6:ok(depth=1),ai_engine:1536.9:ok,telegram_delivery:26.8:ok(chunks=1)
```

Top-level stages: 1.8 + 0.3 + 12.4 + 41.6 + 1536.9 + 26.8 = 1619.8 =
`total_ms`. Nested stages are inside `ai_engine`:
26.7 + 1.2 + 8.9 + 1498.3 + 0.6 = 1535.7 <= 1536.9.

Privacy: the trace and the log line carry a random correlation id, stage names,
durations, outcomes, counts, provider and model names, and bounded-safe reasons
only. They never carry owner or user ids, chat or message ids, message text,
prompts, tool arguments, payloads or credentials. `None` metadata is dropped
instead of printed.

`summary()` P50/P95 scope: percentiles are computed over the snapshots kept in
the bounded deque of THIS process, on top-level `total_ms` only. They cover the
requests that finished in that process since it started (or since the deque
filled), not a durable history; they mix success, failure, timeout and
cancellation; they do not split per provider or per chat; and a restart clears
them.

Tests (`tests/test_ai_latency_instrumentation.py`, 26 tests): timing and
correlation, nesting depth, child tasks, concurrent request isolation, skip and
failure attribution, retries, per-tool outcomes, refused tool calls, the
consumed receipt marker, the `run_sync_db` attribution across the await
boundary, the documented example arithmetic, and the reconciled case where the
history stage keeps `chat_id` while recording `count`.

Instrumentation is observation only: every stage is a no-op outside a trace,
errors inside the trace are swallowed, and no measured value changes what the
pipeline returns.

---

# Task #22 (`Update Bio`) — verification (2026-12-14)

**Status:** VERIFIED COMPLETE IN SOURCE AND TESTS. No production code or test
was changed. This section is the only change.

**Base:** `origin/main` `5c22f992b106f5d3d09bd7c23042f28c03418341`. The local
working tree is 136 commits behind and carries unrelated pending work, so every
check below ran in a detached worktree of `origin/main`; the dirty tree was not
touched.

## What Task #22 is (repository evidence)

`INVESTIGATION.md` (origin/main) defines it: the production Taskloom task id 22,
label `Update Bio`, stores manual routing `gemini/gemini-3.5-flash` while the
owner-wide configuration uses `gemini/gemini-3.5-flash-lite`. Runtime logs showed
`TASK_MODEL_ROUTING_UNAVAILABLE` and `Supabase due task query failed`, although
the query had succeeded. Section 11 of that report lists the required fix.

## Requirement-by-requirement result

| # | Requirement | Status | Evidence |
|---|---|---|---|
| 1 | Stored routes read without the live catalog | **Done** | `task_repository.py:432` maps with `normalize_routing(..., require_catalog=False)`; `test_stored_live_only_model_reads_without_any_catalog`, `test_stored_manual_route_survives_restart_and_due_query` (task id 22) |
| 2 | Catalog membership is status-aware | **Done** | `task_model_routing.catalog_snapshot` marks a list authoritative only for discovery status `ok` + source `api`; `model_discovery` records the failing status instead of caching the curated list as the catalog |
| 3 | Row mapping separated from transport | **Done** | `TaskRepositoryMappingError`, `_map_record`/`_map_rows` applied after the transport `try` in `list_due_tasks` (`task_repository.py:1432-1440`); `test_mapping_error_is_not_a_supabase_transport_failure` |
| 4 | Precise routing reason per condition | **Done** | `ROUTING_REASON_*` taxonomy (`task_model_routing.py:47-53`); tests for invalid, not_registered, cooling, attempted, request_failed |
| 5 | Provider matrix and reason persisted | **Done** | `TaskPreparationError.routing_reason`/`provider_matrix` (`task_execution.py:228-280`, `467-479`); `test_failed_execution_persists_matrix_and_routing_reason` |
| 6 | Relationship to the durable candidate pool | **Partial, documented** | Definition-time validation still needs an authoritative catalog and reports `catalog_unavailable` (pinned by `test_catalog_unavailable_is_distinct_from_invalid_structure`). The Test Modules pool is never treated as a catalog. The second clause — accept a pool-proven pair while discovery is empty — is **not implemented**. It does not affect Task #22, whose route is already stored and now read structurally. |
| 7 | Empty fallback list is not exhaustion | **Done** | `manager.py:1878-1896`: manual route with no configured fallbacks returns `no_remaining_configured_candidate` and `fallback_exhausted=False`; `test_empty_configured_fallback_list_is_not_exhaustion` |
| 8 | Occurrence snapshot stays immutable and is not re-derived | **Done** | `test_occurrence_snapshot_is_deep_copied_and_immutable`; execution normalizes the snapshot structurally (`task_execution.py:2310`) |
| 9 | Focused regression tests added | **Done** | `tests/test_task_routing_reliability.py` (556 lines) plus the snapshot and model-routing suites |

## Bio execution path (unchanged, reviewed)

`Menu` → Bio panel (`backend/bot/handlers/bio.py`) → `bio_service.do_text` /
`do_template` / `do_mood` → `_apply_profile` → `bio_guardian.guard_bio_mutation`
→ `UpdateProfileRequest(about=...)` → `update_bio_state(last_bio=...)`.
Scheduled updates use `profile.scheduler` → `ProfileEngine.updater` → the same
single `UpdateProfileRequest`, also behind the guardian. The stored-routing
defect was upstream of this path (the task row could not be read), so no Bio
code needed a change.

## Tests actually run

Python 3.12.3, telethon 1.43.0, dependencies from `backend/requirements.txt`.

| Command (in the `origin/main` worktree) | Result |
|---|---|
| `pytest tests/test_task_routing_reliability.py tests/test_task_routing_snapshot.py tests/test_task_model_routing.py tests/test_preparation_failure_diagnosis.py -q` | **64 passed** |
| `pytest tests/test_15_bio_username.py tests/test_bio_guardian.py tests/test_bio_source_display.py tests/test_current_bio_determinism.py tests/test_get_bio_full_profile.py -q` | **91 passed** |
| `pytest tests/test_taskloom_model_routing.py tests/test_task_wizard.py -q` | **61 passed** |
| `py_compile` on the routing, repository, execution, discovery, manager, bio and profile modules | exit 0 |

The full suite was not run: no implementation change was made, so the focused
groups above are the required verification.

## Not verified live

No Supabase row was read, no occurrence was claimed or executed, no provider
request was made, and no Telegram profile was read or changed. The deployed
build was not inspected. Task #22 recovery in production remains unproven until
its next occurrence runs.

---

# Implementation Report — Application-response egress attribution (2026-12-14)

**Status:** IMPLEMENTED · TESTED OFFLINE · NOT COMPARED WITH RENDER.

This pass verified the existing attribution module against `origin/main` and
closed its last uninstrumented outbound seam: the HTTP responses this process
serves. No Render setting, environment variable, deployment, schema or SQL was
changed.

## Correction to the earlier investigation

The earlier report was produced from a working tree **136 commits behind**
`origin/main` and concluded that no `RENDER_EGRESS_ATTRIBUTION` implementation
existed. That conclusion was wrong for the current tree. `origin/main` contains
`backend/observability/egress_attribution.py` (commit `7842c0a`), its call-site
labelling (`cac17e3`), and `backend/runtime/telethon_traffic.py`. This pass
reused that one module rather than adding a second measurement system, because
the task also requires reusing existing instrumentation and forbids a second
scheduler, client or update loop.

## Verified existing seams (source read)

| Source | Boundary | Function |
|---|---|---|
| Telegram self transport | Telethon `Connection.send` / `recv`, counting subclass | `telegram_connection_class` |
| Telegram helper transport | same, separate category | `telegram_connection_class` |
| Telegram uploads | Telethon cumulative `progress_callback` | `TelegramUploadTracker` |
| Telegram downloads | completed payload path/bytes, INBOUND | `record_telegram_download` |
| Supabase | `httpx` request/response event hooks on `HTTP1Session` | `sync_client_kwargs("supabase_rest", ...)` |
| Each AI provider | `httpx` hooks with the provider name as a closed label | `async_client_kwargs("ai_provider", self.name)` |
| AI discovery | same hooks, `ai_discovery` category | `request_category(...)` |
| STT / TTS providers | same hooks, `stt_provider` / `tts_provider` | `sync_/async_client_kwargs` |
| Render API | same hooks, `render_api` | `async_client_kwargs("render_api", "render")` |
| Other HTTP | `other_known_http` fallback category | `_safe_category` |

Request bodies use `Content-Length` (exact; a chunked body is reported
unmeasured). Response bodies are INBOUND and counted only as consumed. Neither
reads, copies or logs a payload.

## The missing seam: application responses

Every response this process serves (`/health`, `/api/*`, `/assets/*`, `/guide/*`,
SPA fallback, including `FileResponse` and streamed bodies) left the process
unmeasured. Render bills those bytes.

Added, all inside the same module and the same five-minute flush:

- **Category** `app_http_response`, with fixed route-class labels `health`,
  `api`, `assets`, `guide`, `spa`. No path, query, header or body can become a
  label.
- **`AppResponseMiddleware`** — pure ASGI middleware. It forwards every message
  unchanged and adds only `len()` of each `http.response.body` chunk, so nothing
  is buffered and streaming stays streaming. One operation per response is
  recorded when the app returns; a response that never started is
  `unmeasured_operations`, a stream cut by a disconnect keeps the bytes it
  actually emitted and is marked failed, and a nested second copy is a
  pass-through (scope marker) so retries or duplicated wrapping cannot double
  count.
- **Process totals** — flat `process_totals` / `process_transport_totals`
  accumulated since process start, never rolled by the month boundary and
  cleared only by restart or `reset()`. The five-minute totals line now carries
  `process_exact_payload_bytes`, `process_exact_inbound_bytes`,
  `process_operation_count` and `process_transport_outbound_bytes`.
- **Wiring** — `backend/web/app.py` adds the middleware once, at import. It is a
  pass-through unless `RENDER_EGRESS_ATTRIBUTION` is exactly `1`.

## Files changed

- `backend/observability/egress_attribution.py` — category, labels, middleware,
  process totals, docstring.
- `backend/web/app.py` — add the middleware.
- `tests/test_egress_asgi.py` (new, 12 tests).
- `AGENTS.md` — the env row now names the ASGI response seam.
- `IMPLEMENTATION_REPORT.md` — this section.

## Emitted format (unchanged shape, new category)

```
[RENDER_EGRESS] window=... category=app_http_response label=api exact_payload_bytes=N ... scope=process
[RENDER_EGRESS] window=... totals ... month_exact_payload_bytes=N process_exact_payload_bytes=N process_exact_inbound_bytes=N process_operation_count=N process_transport_outbound_bytes=N render_monthly_bytes=... note=application_payload_only_not_render_bandwidth
[EGRESS_ATTRIBUTION_REPORT] window=... method=telethon_transport+http_body coverage=partial ... residual_bytes=... note=transport_excludes_tcp_tls_dns_retransmits
```

## Tests actually run

| Command | Result |
|---|---|
| `pytest tests/test_egress_asgi.py tests/test_egress_attribution.py tests/test_egress_nat_attribution.py tests/test_render_bandwidth_panel.py tests/test_bandwidth_panel.py -q` | **112 passed** |
| `pytest tests/test_69_guide_site.py tests/test_optional_traffic_control.py tests/test_13_model_selection.py tests/test_model_tester.py -q` | **119 passed** |
| Full suite `pytest tests -q` | **8526 passed, 27 skipped, 0 failed** (197.51 s) |
| `py_compile` on the changed modules | exit 0 |
| `git diff --check` | exit 0 |

## Remaining blind spots

- Render's own NAT/egress metric remains authoritative. Application counters
  exclude TLS records, TCP/IP headers, retransmissions, DNS and any traffic
  from code paths that bypass the instrumented clients.
- Telegram transport counts framed MTProto payload, not wire bytes; upload
  payload counters and transport counters are separate channels and are never
  added together.
- HTTP request bodies with unknown length (chunked/streamed) are reported as
  unmeasured, not estimated.
- Application responses are counted when handed to the server's `send`; the
  server's own buffering means bytes accepted can slightly differ from bytes
  acknowledged on the wire.
- Counters are process-local and lost on restart; no database or telemetry
  store was added.
- No deployed measurement was compared with Render's service-level egress, so
  bandwidth is **not** yet attributed to sources in production.

---

# Implementation Report — Scheduled-message exclusion on the batched reaction engine (2026-12-14)

**Status:** IMPLEMENTED · TESTED OFFLINE · NOT LIVE VERIFIED.

No live Telegram, Supabase or provider request was made from this workspace.
All checks ran against in-process fakes and the local test suite.

## What was ported

Intelligent Reaction must not evaluate a message that a claimed scheduled
Taskloom occurrence emitted. The backed-up local implementation
(`refs/backups/2026-12-14/primary-worktree`, commit `7a1f320`) enforced that on
the old single-message engine. This change ports ONLY that behavior to the
current batched engine on `origin/main` (`19abd0f`).

`backend/services/scheduled_message_origin.py` is a process-local registry of
exact `(chat_id, message_id)` pairs. A pair is recorded only from the trusted
`SCHEDULED_OCCURRENCE_EXTRA` marker that `TaskExecutionCoordinator` writes from
runtime state, and only when Telegram returned a usable identity. The map is
bounded (512 entries) and expires entries after 1800 seconds. Text, a
destination alone, a time window or a cadence can never suppress a message.

Recording callers on the current tree:

- `SendMessageTool` records a scheduled `send_message` action.
- `AskOwnerTool` records a scheduled question.
- `TaskExecutionCoordinator._deliver_result` records a result delivery.
- `RuntimeSupervisor._notify_sender` records an outcome notification.

`process_outgoing_message` checks the registry FIRST, after the existing owner
and inline-origin gates. The check runs before the dedup registry, pending
input, settings, probability draw, catalog read, provider resolution, the
coalescing queue and the AI request. A scheduled message returns
`skipped_scheduled_task` and costs nothing. Because the gate is before
`_submit`, it can never join an in-flight or future batch.

## What was not ported, and why

The backup also contained per-message stage timing (`_EvaluationTimer`,
`_log_timing`, catalog cache statistics) and a lazy `reply_loader`. The current
engine sends several independent messages in ONE provider request and ONE
catalog read. Those stages are shared, so a per-message duration would be an
invented allocation, not a measurement. `reply_loader` belonged to the old
single-message execution path and has no batch equivalent. Both remain in the
verified backup and are intentionally absent here. No upstream reaction logic
was removed or rewritten.

## Files changed

| File | Change |
|---|---|
| `backend/services/scheduled_message_origin.py` | new bounded exact-identity registry |
| `backend/services/intelligent_reaction_service.py` | provenance gate + `skipped_scheduled_task` |
| `backend/ai/tools/message.py` | record a scheduled send |
| `backend/ai/tools/question.py` | record a scheduled question |
| `backend/ai/task_execution.py` | record a scheduled result delivery |
| `backend/runtime/supervisor.py` | record a scheduled outcome notification |
| `tests/test_intelligent_reaction_scheduled_exclusion.py` | 11 focused regression tests |
| `INVESTIGATION.md`, `IMPLEMENTATION_REPORT.md` | verified facts |

## Tests actually run

| Command | Result |
|---|---|
| `pytest tests/test_intelligent_reaction_scheduled_exclusion.py -q` | **11 passed** |
| `pytest tests/test_intelligent_reaction.py tests/test_task_send_execution.py tests/test_task_durable_answer.py tests/test_task_execution.py -q` | **171 passed** |
| Full suite `pytest tests -q` | **8537 passed, 27 skipped, 0 failed** (200.74 s) |
| `py_compile` on the changed modules | exit 0 |
| `git diff --check` | exit 0 |

## Limits

- Telethon normally filters the client's own outgoing updates from handler
dispatch. The registry makes exclusion explicit for any delivery path that
does reach `events.NewMessage` (difference replay, a second worker, a client
upgrade). It is process-local and does not survive a restart.
- The registry cannot suppress a message whose send returned no usable
identity. That is reported and nothing is recorded, rather than guessing.
- No live delivery or reaction was observed.
