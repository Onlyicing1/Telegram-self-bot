# Implementation Report — Per-Chat AI Interaction Modes (2026-12-20)

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS)

**Inspected baseline:** `origin/main` `c7b03896ae8473dbeff3c5effc8a5a67cf4557ba`

**Status:** implemented, tested, and documented locally. No database migration,
SQL, Supabase write, new table/column, secret, Render change, deployment,
second executor, scheduler, Telegram client, update loop, or change to
`DATABASE_ARCHITECTURE.md` was made. Live Telegram behavior was not verified.

## 1. Confirmed existing capabilities and constraints

- The canonical AI path is `backend/bot/handlers/ai_unified.py::_execute_ai`,
  using the existing `ProviderManager`/engine, `ToolRegistry`, `ToolExecutor`,
  and `backend/ai/tools/delivery.py` edit/reply delivery.
- AI settings panels/actions live in `backend/bot/handlers/ai.py` and use the
  existing `InlinePanelBuilder`, panel registry, action handlers, and helper
  callback router.
- The Helper Bot is an optional separate Telethon client
  (`backend/helper/client.py`). It can send/edit/delete messages that IT owns
  (subject to privacy/membership/permissions), but it cannot edit or delete
  Self-Bot messages. The Self-Bot owns its own original messages and removes
  them through its existing client.
- Existing durable key/value JSON documents use
  `db_client.settings_document_state` / `settings_document_write` in the
  existing `bot_settings` store (for example `ai_model_candidates:v1`,
  `ai_automatic_fallback:v1`, and optional-traffic controls). No new schema is
  needed.
- Helper message edits for the answer panel are performed through the Helper
  client itself, so the existing panel renderer's font styling and self-client
  edit path do not overwrite the Helper message.
- Media Analysis and Saved Items remain isolated from Telegram context; no
  code in those paths was changed.

## 2. Implementation completed

- **Modes and persistence** (`backend/ai/chat_modes.py`): global default
  (`edit` by default) plus independent per-chat overrides with
  `inherit`/default clearing, stored in the existing
  `ai_chat_interaction_mode:v1` `bot_settings` document. Unreadable or invalid
  documents fail safe to Edit and refuse writes; configured chats have no
  fixed count limit (UI paginates 8 per page).
- **Request registry and Helper delivery** (`backend/ai/chat_interaction.py`):
  bounded request records in `ai_chat_interaction_requests:v1` (active records
  kept, recent terminal records bounded). Replace registers the full prompt
  before any delete, sends a Helper placeholder containing the prompt excerpt,
  persists the Helper handoff, and only then deletes the exact
  `(chat_id, message_id)` original through the self client. If registration
  or placeholder fails, the original stays intact and `_execute_ai` falls
  back to Edit. If final Helper delivery fails, the owner's account sends a
  fallback response and the prompt remains in the registry/placeholder.
- **Hybrid** preserves the original and sends the normal answer via new reply
  message(s), then sends a Helper companion with chat-mode, source, and
  dismiss buttons; companion failure never blocks or alters the answer.
- **Delivery** (`backend/ai/tools/delivery.py`): `DeliveryResult.message_ids`,
  public `render_answer_chunks`, and `preserve_request=True` reply mode; the
  default Edit path and its call signature are unchanged.
- **Snapshot and callbacks**: `_execute_ai` snapshots the effective mode once
  at request start; later mode changes apply only to later requests. Helper
  response callbacks validate the clicked `chat_id` plus no closed record,
  matching owner, and request id, and are idempotent. Source URL buttons are
  extracted only from real `web_search`/`web_fetch` tool result records stored
  with the request; invalid schemes and duplicates are dropped.
- **UI** (`backend/bot/handlers/ai_chat_mode.py` plus `ai.py`): AI Settings
  shows the global default/override count and an `Interaction mode` button;
  the current-chat view switches mode immediately, and the manage view lists
  all configured chats with pagination. Registered through the existing
  panel/action/inline-builder registries in `backend/bot/router.py`.
- **Lifecycle/runtime**: added `attach_external_session` / `detach_session` to
  the existing lifecycle session manager so Helper callbacks resolve exact
  Helper message coordinates; startup preloads the mode document
  (`backend/runtime/supervisor.py`).

## 3. Files changed

- `backend/ai/chat_modes.py` (new)
- `backend/ai/chat_interaction.py` (new)
- `backend/bot/handlers/ai_chat_mode.py` (new)
- `backend/ai/tools/delivery.py` (modified)
- `backend/bot/handlers/ai_unified.py` (modified)
- `backend/bot/handlers/ai.py` (modified)
- `backend/helper/lifecycle.py` (modified)
- `backend/bot/router.py` (modified)
- `backend/runtime/supervisor.py` (modified)
- `tests/test_chat_interaction_modes.py` (new)
- `AGENTS.md`, `INVESTIGATION.md`, `IMPLEMENTATION_REPORT.md` (updated)

## 4. Tests and exact results

- New focused suite: `tests/test_chat_interaction_modes.py` — **26 passed**.
  Covers global default/override/inherit persistence, unreadable fail-closed,
  25 configured chats without a cap, mode snapshot, registration → helper
  send → original delete ordering, registration/handoff failure prompt
  preservation, Helper send failure Edit fallback, final Helper failure self
  fallback, real source records/buttons/reload, chat/owner/closed callback
  validation and idempotency, pagination, Edit/Hybrid/Replace integration,
  unchanged Edit behavior, and delivery preserve-request behavior.
- Focused/regression batch (15 files including settings UX, AI output
  pipeline, provenance, task wizard bridge, latency, media delivery, silent
  delete, presentation redesign, Telegram context, optional traffic, model
  candidates, automatic fallback, web fetch): **497 passed**.
- Full suite `.venv/bin/python -m pytest -q --asyncio-mode=auto`:
  **8,718 passed, 27 skipped** in **204.78s** (exit 0).
- Compilation check `.venv/bin/python -m compileall -q backend tests`: exit 0
  (verified after final edits).
- `git diff --check`: exit 0 (verified after final edits).

No live Telegram/Render verification was performed. Tests use fake/scripted
Telegram clients, helpers, and engines; handler/render/storage behavior is
verified, not Telegram client rendering or real network delivery.

## 5. Database changes required

None. Only the existing `bot_settings` JSON document mechanism is used
(`ai_chat_interaction_mode:v1` and `ai_chat_interaction_requests:v1`). No SQL,
Supabase change, new table/column, or `DATABASE_ARCHITECTURE.md` edit was made.

## 6. Telegram limitations not verified live

- A real Helper Bot can send to the owner's private chat only after the owner
  has started that bot, and to groups/supergroups only when it is a member
  with send/edit/delete rights. Failure is handled by the safe fallbacks above.
- Helper Bot cannot edit/delete Self-Bot messages; original deletion therefore
  uses the self client and requires the owner's account permission in that
  chat. If deletion fails, the Helper panel still carries the prompt/answer.
- Helper callback buttons require the existing owner gate/callback session and
  the Helper message's exact `(chat_id, message_id)` session attachment.
- Local test environment uses fake clients only; no real Telegram message was
  sent, edited, or deleted.

## 7. Remaining work and required live test

- Required live check after deployment (not performed here): open Settings →
  AI → Interaction mode, set Replace/Hybrid/Inherit for a real chat, send a
  real AI request with Helper Bot enabled, verify placeholder registration,
  original deletion/permission behavior, Helper answer/buttons, source URLs,
  mode switching, Dismiss idempotency, and fallback when Helper is disabled or
  lacks chat permission.
- No code deployment or Render configuration change was made.

---

# Follow-up Report — AI Replace Mode Presentation Fix (2026-12-25)

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS)

**Inspected baseline:** `origin/main` `cc38d4c510292edd4d72cc3ef68d35f6fb155bda`

**Status:** implemented, tested, and documented locally. No database/SQL,
Supabase change, Render configuration change, deployment, second executor,
second scheduler, Telegram client, or update loop was added.
`DATABASE_ARCHITECTURE.md` was not changed. Live Telegram behavior was not
verified here.

## 1. Root causes proven in source

- The Replace Working message was a direct Helper Bot message and its final
  edit used `helper.edit_message(chat_id, message_id)`; when that was refused,
  `_send_helper_message` sent the final answer as a NEW message and left the
  Working message untouched. Multi-chunk answers were always sent as extra
  messages (`chunks[1:]`).
- `reply_answer_rows` used `add_url` per source and `add_row` per control;
  both `InlinePanelBuilder` methods create a one-button row, so every button
  was full-width and stacked vertically.
- The Replace path bypassed the existing inline-query/menu flow and used the
  chunked renderer instead of fitting one message.

## 2. Changes

- **Inline Working flow** (`backend/ai/chat_interaction.py`,
  `backend/bot/handlers/ai_chat_mode.py`): registered the `ai_reply` inline
  builder and send the Working message through `inline_engine.trigger` (the
  existing inline-query flow used by panels). The initial inline result
  carries the final compact keyboard; the SAME message (same chat/message id)
  is edited in place for status and final text through the self client
  (`edit_message(chat_id, message_id, text)`, keyboard preserved). No final
  message is sent on the normal path and no chunk loop exists.
- **Final content** (`backend/ai/tools/delivery.py`,
  `backend/ai/chat_interaction.py`): added `render_answer_message` (shared
  normalization + exact RTL-aware question/answer connector layout +
  provenance, no splitting). The final message includes answer text AND source
  references from real `web_search`/`web_fetch` records. Oversized text is
  summarized to fit ONE Telegram-sized message (`delivery.SAFE_LIMIT`): active
  provider summarization first (`engine.provider_manager.chat`), deterministic
  whole-sentence/line extractive fallback second, with source references
  always appended. No blind truncation and no extra messages.
- **Compact keyboard** (`backend/ai/chat_interaction.py`): row 1 =
  `[Sources] [Continue Search] [Answer Is Wrong]`; row 2 =
  `[Chat mode] [Dismiss]`. Source URL buttons are in the Sources subview and
  come only from stored real records.
- **Callbacks** (`backend/bot/handlers/ai_chat_mode.py`,
  `backend/ai/chat_interaction.py`): `ai_reply_continue` / `ai_reply_wrong`
  validate owner, click chat, request id, closed state and completed status,
  claim once in the request record, and send a reply-to-AI follow-up through
  the canonical outgoing-message AI flow. Views edit via the Helper Bot's
  inline callback edit (`event.edit`), with transport-aware fallback. Dismiss
  and failed-handoff deletion use the owner principal matching the message
  (self client for inline messages, Helper client for Hybrid companion).
- **Hybrid** (`backend/bot/handlers/ai_unified.py`,
  `backend/ai/chat_interaction.py`): companion keeps the same compact rows and
  stores the actual delivered reply message id as `answer_message_id` for
  follow-up callbacks. Hybrid answer delivery is unchanged.
- **Fallbacks preserved**: registration or inline Working send failure keeps
  the original and falls back to Edit; helper-handoff persist failure deletes
  the Working inline message and keeps the original; only an in-place final
  edit failure uses the failure-only self-client fallback send, with the
  prompt kept in the registry.

## 3. Files changed

- `backend/ai/tools/delivery.py`
- `backend/ai/chat_interaction.py`
- `backend/bot/handlers/ai_chat_mode.py`
- `backend/bot/handlers/ai_unified.py`
- `tests/test_chat_interaction_modes.py`
- `AGENTS.md`, `INVESTIGATION.md`, `IMPLEMENTATION_REPORT.md`
- `DATABASE_ARCHITECTURE.md` unchanged (no DB change)

## 4. Tests and results

- `tests/test_chat_interaction_modes.py`: **33 passed**.
- Focused/regression batch (6 files): **182 passed**.
- Full suite `.venv/bin/python -m pytest -q --asyncio-mode=auto`: **8,725
  passed, 27 skipped** in **213.72s** (exit 0).
- `compileall` and `git diff --check`: verified after final edits.

Automated tests use fake/scripted self and Helper clients, the real inline
builder/renderer, in-memory `bot_settings`, and a fake provider manager. They
verify the final message id/edit path, keyboard row structure, long-response
summarization, callbacks, and regressions. They do not prove live Telegram
rendering or server-side edit/keyboard behavior.

## 5. Database changes

None. No new table/column/migration was added; request records still use the
existing `ai_chat_interaction_requests:v1` `bot_settings` document (additive
fields only).

## 6. Remaining live verification gaps

- Real Telegram behavior after deployment (not performed here): inline-query
  Working message delivery, self-client text edit preserving the Helper inline
  keyboard on that message, Helper inline callback edit/keyboard swaps,
  original deletion rights, source/dismiss/continue/wrong callbacks in the
  owner's actual chats, and provider summarization latency/quality with a real
  provider.
- The existing fallback still sends a separate self-client message if the
  in-place edit itself is refused by Telegram; this is failure-only and leaves
  the prompt in the registry.

---

# Implementation Report — Final Automatic Fallback UX and Runtime Contract

**Date:** 2026-12-17

> **Follow-up remediation (baseline `origin/main` `9216a89`)** — verified fixes
> for Task editor stale-version saves, Automatic Fallback persistence, and the
> shared model-catalog cache are documented in section 6 below.


**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS)

**Baseline:** `origin/main` `b058e10c1bd9151173006b21540c903280209fd9`

**Status:** implemented, tested, and documented. No database migration, Supabase
change, secret, deployment, scheduler, executor, ToolRegistry, or routing
system change was made. Live Telegram/provider behavior was not tested.

---

## 1. Requirement and result

Task creation, Task editing, and Update Bio may expose **only** the Automatic
Fallback on/off toggle for fallback behavior. Users never select, view, order,
scope, add, remove, or otherwise manage fallback models. The canonical manual
task route is now:

```json
{"mode": "manual", "provider": "<primary-provider>", "model": "<primary-model>", "fallback": true}
```

- **Automatic Fallback disabled** (task toggle off, or global switch off):
  only the primary model is attempted; failure is honest and no model switch
  happens.
- **Automatic Fallback enabled** (task toggle on and global switch on): the
  existing `ProviderManager` tries the primary and then eligible alternatives
  from the dynamic shared Model Testing `AVAILABLE` pool, bounded by the
  existing execution limit of 3 shared candidates per request.
- Alternatives exclude the primary, duplicates, untested/failed/unavailable
  models, disabled/missing-credential/unhealthy providers, cooling or
  quarantined providers/models, tool/JSON-incompatible models, and pairs
  already attempted in the same execution.
- The shared pool is discovered dynamically on each request. Newly eligible
  Model Testing models participate without editing the Task.
- Legacy stored `fallback_scope`/`fallbacks` fields are tolerated on read,
  ignored at runtime, and stripped by validated writes. They cannot
  reintroduce selectors or restrict the shared pool. No migration is needed.

## 2. Changes by file

| File | Change |
|---|---|
| `backend/ai/task_model_routing.py` | Removed fallback-list/scope fields, constants, validation, deduplication and ordering from canonical routing. Legacy input keys are ignored/stripped; `normalize_routing` returns only `{mode, provider, model, fallback}`. `routing_pairs` returns only the primary. `describe` shows `Automatic Fallback off/on (shared pool of Model Testing models)`. Existing primary catalog validation and error taxonomy preserved. |
| `backend/ai/task_wizard.py` | Removed `fallback_scope`, `fallback_entries`, `fallback_pick_provider` and fallback provider/model steps from `TaskDraft`. `draft_routing` and `build_candidate` emit only the canonical primary + toggle. `draft_from_task` ignores legacy lists. Review shows `Automatic Fallback: On/Off`. |
| `backend/bot/handlers/taskloom.py` | Deleted all fallback provider/model pages, lists, ordering controls, scope buttons and fallback-management callbacks. Model page shows only primary selection and the Automatic Fallback toggle. Legacy fallback callbacks/steps are refused or mapped to the single model page. Applied uniformly to creation, editing and Update Bio because they share this wizard path. |
| `backend/ai/providers/manager/manager.py` | Manual routing now uses only the primary plus the shared Model Testing pool when the task toggle and global switch are both on. Removed legacy configured fallback pairs and evidence fields (`configured_fallbacks`, `fallback_scope`). Shared candidates are dynamically discovered, primary-excluded, deduplicated and bounded at 3; existing eligibility/health/capability/tool checks and diagnostics remain. Exhaustion is reported truthfully. |
| `AGENTS.md` | Updated canonical shared Automatic Fallback contract. |
| `DATABASE_ARCHITECTURE.md` | Updated `ai_tasks.model_routing` and occurrence execution documentation to the canonical toggle-only route, legacy-list ignore/strip behavior, and updated evidence fields; explicitly notes no migration needed. |
| `tests/test_automatic_fallback_contract.py` | New regression suite covering the full UX/runtime contract, Update Bio parity, legacy safety, dynamic pool, exclusions, and disabled behavior. |
| `tests/test_taskloom_model_routing.py` | Updated to primary + toggle contract, legacy stripping/ignoring, no fallback management UI, and shared-pool runtime behavior. |
| `tests/test_task_routing_shared_fallback.py` | Updated ordering to primary then shared pool; legacy explicit lists ignored; global-off gate primary-only; evidence no longer lists configured fallbacks. |
| `tests/test_task_routing_reliability.py` | Updated stored legacy route, disabled fallback, request-failure, and metadata tests to shared-pool/legacy-ignore semantics. |
| `tests/test_task_routing_snapshot.py` | Updated snapshot normalization/storage tests to canonical toggle-only route; legacy configured fallback is ignored and shared candidate used only when eligible. |
| `tests/test_automatic_model_fallback.py` | Updated manual route helpers and assertions; legacy lists ignored in both global-off and global-on cases; dynamic pool updated route unchanged. |
| `tests/test_task_model_routing.py` | Updated manual routing fallback-progression test to use the dynamic shared pool instead of an embedded fallback list. |
| `IMPLEMENTATION_REPORT.md`, `INVESTIGATION.md` | Final implementation/investigation reports. |

No SQL, schema migration, secret, Render setting, deployment, second executor,
second scheduler, or second router was added.

## 3. Regression coverage added

`tests/test_automatic_fallback_contract.py` proves:

1. **Creation flow**: mode/provider/model pages never request or render
   fallback-model selectors, lists, scope, order or management buttons; only
   primary selection and the Automatic Fallback toggle exist; legacy
   `model_scope`/`fb_*` callbacks are refused; stored routing is canonical.
2. **Update Bio flow**: creation and editing show exactly the same toggle-only
   contract; saving on/off persists only the toggle; review label is
   `Automatic Fallback: On/Off`.
3. **Legacy stored lists**: legacy fields are stripped by
   `TaskCandidate`/creation/update/execution normalization and hidden from the
   editor; unchanged updates preserve canonical primary/toggle; arbitrarily
   long/invalid legacy entries are ignored without validation.
4. **Dynamic pool**: Model Testing `AVAILABLE` candidates are used automatically;
   untested/failed/cached entries never enter the pool; a newly eligible model
   serves the next execution without editing the stored Task route or dict.
5. **Exclusions**: primary duplicates, failed/unavailable models, disabled or
   uncredentialed/unhealthy providers, cooling/quarantined providers and
   models, tool-incompatible models and non-tool-capable providers are skipped
   with precise reasons; only the eligible tested model serves.
6. **Disabled fallback**: task toggle off or global switch off attempts the
   primary only and never switches models.
7. **Update Bio runtime**: the stored toggle-only route drives the shared pool
   when on and primary-only behavior when switched off.

Existing focused suites were updated to the same contract and remain green.

## 4. Validation

| Check | Result |
|---|---|
| Focused contract/routing/wizard/editor/ui suites | **222 passed** |
| Full suite `PYTHONPATH=/tmp/pydeps2:. python3 -m pytest -q` | **8,585 passed, 27 skipped** (231.34s) |
| `python3 -m compileall -q backend tests` | exit 0 |
| `git diff --check` | exit 0 |

No live Telegram/Render execution, production Task #22 run, live Model Testing
discovery, or provider/model behavior is claimed. Tests use scripted providers
and in-memory repositories; Telegram UX is verified at handler/render level.

## 5. Known limits and preserved examples

- **No live Telegram UI session.** Handler/render tests verify buttons and
  callback data, not Telegram client rendering.
- **Production Model Testing pool not inspected.** Dynamic pool tests exercise
  the existing runtime candidate-feed path, not live discovery traffic.
- **No production provider call or deployment.** No secrets or Render settings
  changed.
- **Legacy rows are not migrated.** Old stored fallback fields may remain in
  the database until a validated write; all application reads/runtime ignore
  them safely.

This latency reference example is preserved because
`tests/test_ai_latency_instrumentation.py` parses it from this report:

## 6. Follow-up: task editor stale version, fallback persistence, catalog cache

Inspected baseline: `origin/main` `9216a8900453e800e1dbf8b0c67d26637b686756`.

### Confirmed root causes and implemented fixes

1. **Task editor stale-version saves**
   - Confirmed: `ai_tasks.version` is the shared CAS token and runtime
     bookkeeping (the scheduler's `advance_next_run` writing `next_run_at`)
     increments it. An open edit form therefore failed stale even when the
     task DEFINITION had not changed; a genuine concurrent definition edit
     correctly failed stale, and Reload rebuilt the editor from the current
     task version.
   - Fix: `TaskDraft` now records a canonical `editing_base` fingerprint of the
     editable definition when the editor opens (`definition_fingerprint`). On a
     CAS miss in `_wizard_create`, the task is re-read: only when the stored
     definition still exactly matches the opened base (runtime-only version
     bump) does the handler rebase to the current version and retry the same
     CAS `update_definition`. Any real definition change still returns the
     stale notice and writes nothing; explicit Reload still re-prefills from the
     current stored task and adopts its version.
2. **Automatic Fallback persistence**
   - Confirmed: the toggle-only route `{mode, provider, model, fallback}` was
     already used by the wizard and in-memory repository, but the Supabase
     update path serialized the RAW incoming `model_routing` map after only
     validating the merged copy. Legacy list/scope fields in an update could
     therefore be persisted instead of the canonical primary + toggle. The
     global Model Fallback panel also read the in-memory cache without first
     loading the durable settings document.
   - Fix: Supabase `update_task` now writes the normalized
     `merged["model_routing"]`, so the canonical fallback boolean persists and
     legacy fields are stripped. The Model Fallback panel/toggle uses
     `fallback_settings.ensure_loaded()` so the persisted setting is shown and
     toggled only after the durable document is loaded. No schema change or
     new column was added; the existing `ai_tasks.model_routing` JSON format
     carries the contract.
3. **Model catalog cache**
   - Confirmed: Taskloom kept a second process cache (`_MODEL_CATALOGS`) that
     could stay stale after the shared `model_discovery` cache was refreshed by
     Model Testing or another caller. Separately, opening Test Modules always
     called `test_snapshot.load_snapshot()` even when the authoritative
     in-memory `_last_test_payload` already held the latest results.
   - Fix: removed `_MODEL_CATALOGS` from Taskloom. `_model_choices` reads the
     shared `model_discovery` cache through `catalog_models`; status reads the
     same cache's recorded fetch status/source; `reset_model_catalog_cache`
     clears the shared cache. `_ai_test_models_action` returns the in-memory
     `_last_test_payload` when it has results and only reads the durable
     snapshot on a cold process. No additional polling, cache, or registry was
     added.

### Regression coverage and validation

- New `tests/test_editor_fallback_catalog_regressions.py` covers: runtime-only
  version advance saving without stale while preserving edits; real concurrent
  definition change still failing stale and Reload adopting current version;
  fallback ON surviving save, reopen and later updates; Supabase persistence of
  the canonical toggle and legacy-field stripping; selector visibility of
  shared-cache refreshes without a second cache; and Test Modules reopening
  from the in-memory payload with no DB snapshot read while showing newly
  eligible models after refresh.
- Existing ON/OFF runtime behavior remains covered by
  `tests/test_automatic_fallback_contract.py` and
  `tests/test_automatic_model_fallback.py`.
- Focused suites: 186 passed (task editor, routing, contract, selector catalog,
  model tester snapshot/grid, repository, automatic fallback).
- Broader suite (`PYTHONPATH=/tmp/pydeps:. python3 -m pytest -q`): 8,586
  passed, 27 skipped; 5 failures only in `tests/test_egress_attribution.py`
  caused by the test environment resolving httpx 0.29.0 instead of the pinned
  httpx 0.27.0. Re-running that file with httpx 0.27.0 installed in an isolated
  path: **55 passed**.
- `python3 -m compileall -q backend tests`: exit 0.
- `git diff --check`: exit 0.

```
AI_LATENCY_TRACE id=9f3a1c7d2e40 outcome=success total_ms=1619.8 stage_count=11 dropped=0 skipped=0 provider=gemini model=gemini-2.5-flash provider_calls=2 provider_retries=0 tool_calls=0 db_calls=6 db_ms=48.2 stages=telegram_update:1.8:ok,semaphore_wait:0.3:ok,config_load:12.4:ok,telegram_context:41.6:ok(messages=10),ai_history_restore:26.7:ok(depth=1,count=50),context_build:1.2:ok(depth=1),prompt_build:8.9:ok(depth=1),provider_request:1498.3:ok(depth=1,attempt=1,call=primary),conversation_update:0.6:ok(depth=1),ai_engine:1536.9:ok,telegram_delivery:26.8:ok(chunks=1)
```
