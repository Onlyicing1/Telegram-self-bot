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
