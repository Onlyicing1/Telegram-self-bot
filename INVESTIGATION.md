# Investigation and Implementation: Final Automatic Fallback UX and Runtime

Date: 2026-12-17

> **Follow-up investigation (baseline `origin/main` `9216a89`)** — Task editor
> stale-version root cause, Automatic Fallback persistence gap, and model
> catalog cache findings are recorded in section F below.


Repository: `Onlyicing1/Telegram-self-bot`

Inspected baseline: `origin/main` at
`b058e10c1bd9151173006b21540c903280209fd9`.

## A. Findings before the change

Every layer still exposed or depended on user-selected fallback models:

1. **Schema/validation/serialization**
   - `backend/ai/task_model_routing.py` canonical manual routing included
     `fallback_scope` and `fallbacks`, validated each fallback entry against the
     provider catalog, enforced scope, bounds, deduplication and ordering, and
     returned the list from `normalize_routing` / `routing_pairs`.
   - `TaskDraft` stored `fallback_scope`, `fallback_entries` and
     `fallback_pick_provider`; `draft_routing` serialized them and
     `draft_from_task` prefilled them into the editor.
   - Wizard review showed a fallback list; evidence emitted
     `configured_fallbacks` and `fallback_scope`.
2. **Telegram UI**
   - `backend/bot/handlers/taskloom.py` rendered fallback order/entries, scope
     toggle, add/remove/up/down controls and dedicated fallback provider/model
     pages. The same wizard is shared by Task creation, Task editing and Update
     Bio, so all three exposed fallback-model management.
3. **Runtime**
   - `ProviderManager` tried configured fallback lists from routing (regardless
     of task scope) before appending shared Model Testing candidates, and could
     run a legacy explicit fallback even when the global Automatic Fallback
     switch was off. The task toggle and global switch interaction was
     inconsistent with the final disabled-primary-only rule.
4. **Legacy storage**
   - Old rows could contain `fallback_scope`/`fallbacks`; the canonical
     validator required them to remain in normalized output, so they could
     re-enter drafts, API responses and routing evidence.

## B. Implemented contract

### UX (creation, editing, Update Bio)

- Only primary model selection (auto/manual provider/model) and the Automatic
  Fallback on/off toggle remain. No fallback-model list, selector, scope,
  ordering, add/remove control, extra question or management callback is
  rendered.
- Legacy `model_scope` / `fb_*` callbacks and legacy fallback wizard steps are
  refused or mapped to the single model page without exposing a selector.
- Review shows `Automatic Fallback: On/Off`; the editor round-trips only the
  primary and toggle.

### Schema/validation/serialization

- Canonical manual route is
  `{mode:'manual', provider, model, fallback:<boolean>}`.
- `normalize_routing` accepts legacy `fallback_scope`/`fallbacks` keys for
  old-row compatibility but ignores them completely (no catalog validation,
  bounds or scope checks) and returns only the canonical fields.
- `routing_pairs` returns only the primary pair.
- `TaskDraft`, `draft_routing`, `build_candidate`, `TaskCandidate`,
  `TaskCreationService`, `TaskManagementService.update_definition`,
  `TaskRepository` validation and execution routing all share this canonical
  normalization.
- Unchanged-task updates that omit `model_routing` keep the stored primary and
  toggle; updates carrying legacy fields normalize them away. No DB migration
  was added.

### Runtime

- `ProviderManager.chat` still owns the single routing/retry/health path.
- Primary model is always first.
- Automatic Fallback active only when the task toggle is on **and** the global
  Automatic Fallback switch is on. Otherwise a manual route is primary-only.
- When active, the manager dynamically discovers eligible `AVAILABLE` Model
  Testing candidates from `_automatic_fallback_pairs`:
  - priority provider first, deterministic order;
  - deduplicated and primary-excluded;
  - bounded by the existing `_MAX_SHARED_ROUTING_CANDIDATES = 3` limit;
  - excludes disabled/missing-credential/unhealthy providers, cooling or
    quarantined providers/models, unavailable/404/tool-incompatible models,
    unsupported capabilities, and already-attempted pairs;
  - pool updates apply to the next execution with no Task edit.
- Legacy `fallback_scope`/`fallbacks` are never consulted and cannot restrict
  or extend the pool.
- Retry, cooldown, quarantine, provider eligibility, capability checks,
  prepare-ahead evidence and failure diagnostics are preserved. Evidence no
  longer emits `configured_fallbacks`/`fallback_scope`; it records configured
  primary, actual pair, task/global fallback flags, fallback occurrence/reason
  and bounded attempts.
- Auto routing (`model_routing={}`) remains governed by the global Automatic
  Fallback switch.

## C. Regression coverage

- New `tests/test_automatic_fallback_contract.py` covers creation, editing and
  Update Bio toggle-only UX; legacy callback refusal; legacy stored-list
  stripping in creation/update/execution/draft; dynamic Model Testing pool
  without Task edits; primary/duplicate/failed/unavailable/quarantined/
  incompatible exclusions; disabled task/global fallback primary-only; and
  Update Bio runtime parity.
- Updated `test_taskloom_model_routing.py`,
  `test_task_routing_shared_fallback.py`, `test_task_routing_reliability.py`,
  `test_task_routing_snapshot.py`, `test_automatic_model_fallback.py`, and
  `test_task_model_routing.py` to the canonical contract.
- Existing wizard/editor/UI/manager suites remain green.

## D. Validation results

- Focused contract/routing/wizard/editor/ui suites: **222 passed**.
- Full suite `PYTHONPATH=/tmp/pydeps2:. python3 -m pytest -q`: **8,585 passed,
  27 skipped** (231.34s).
- `python3 -m compileall -q backend tests`: exit 0.
- `git diff --check`: exit 0.

## E. Limits / unverified behavior

- No live Telegram UI session, production provider call, live Model Testing
  discovery, Task #22 execution, or Render deployment was run.
- Tests use scripted providers and in-memory repositories; handler/render
  behavior is verified, not the Telegram client visual rendering.
- Old database rows are not backfilled or migrated; legacy fields remain safe
  because all application read/runtime paths ignore them and validated writes
  strip them.
- No Supabase SQL/schema, secret, Render configuration, scheduler, executor,
  ToolRegistry, or ToolExecutor authority change was made.

## F. Follow-up investigation: editor stale version, fallback persistence, catalog cache

Inspected baseline: `origin/main` `9216a8900453e800e1dbf8b0c67d26637b686756`.

### F.1 Task editor stale-version failure

- Lifecycle traced: task detail Edit button -> `_wizard_panel("edit:<id>")` ->
  `_start_edit` -> `draft_from_task(view.task)` captures `editing_version` ->
  `TaskDraft` -> review -> `_wizard_create` -> `TaskManagementService.
  update_definition` -> repository CAS on `(id, owner_id, version)`.
- Root cause: `version` is one CAS token shared by definition edits AND runtime
  bookkeeping. `TaskScheduler` advances `next_run_at` through
  `repository.advance_next_run`, which writes `version = expected_version + 1`.
  A user editing a scheduled task while it runs therefore got a stale-version
  refusal even though no definition field had changed. Genuine concurrent
  definition writes also correctly increment the version and must not be
  overwritten.
- Fix: `TaskDraft` now stores `editing_base`, a canonical SHA-256 fingerprint
  of the editable definition (`label`, schedule, timezone, actions,
  `ai_instruction`, canonical `model_routing`, destination) captured at open.
  `_wizard_create` on a CAS miss re-reads the task; if the definition
  fingerprint still matches `editing_base`, it updates the draft's version and
  retries the SAME CAS update. If any definition field changed, it keeps the
  existing stale notice and saves nothing. Explicit Reload still rebuilds the
  draft from the stored task and adopts its current version.

### F.2 Automatic Fallback persistence

- Traced toggle UI -> `TaskDraft.fallback_enabled` -> `draft_routing` ->
  `TaskCandidate` / `TaskCreationService` / `TaskManagementService.
  update_definition` -> repository -> `draft_from_task` -> runtime
  `ProviderManager._routing_eligible`.
- Root causes found: (a) `SupabaseTaskRepository.update_task` validated the
  merged row but serialized the RAW incoming `updates["model_routing"]` into
  the PATCH payload, so legacy `fallback_scope`/`fallbacks` fields could be
  written back instead of the canonical primary + toggle; (b) the Model
  Fallback settings panel/toggle read `fallback_settings.current()` without
  ensuring the durable document had been loaded, so a reopened panel could show
  defaults instead of the saved toggle.
- Fix: the Supabase PATCH now writes the normalized
  `merged["model_routing"]` (canonical `{mode, provider, model, fallback}`);
  the fallback panel/toggle now await `fallback_settings.ensure_loaded()`.
  The existing `ai_tasks.model_routing` JSON configuration is reused; no
  schema change or dedicated fallback column is needed.
- Contract preserved: primary-only configuration plus one Automatic Fallback
  toggle; ON uses the shared eligible Model Testing pool dynamically and OFF
  uses only the primary. No per-task fallback model list is stored.

### F.3 Model catalog cache

- Found two distinct cache issues:
  1. Taskloom maintained its own `_MODEL_CATALOGS` snapshot and TTL beside the
     shared `model_discovery` cache used by Model Testing and catalog paths.
     A refresh of the shared cache (or an invalidation of it) did not update
     the selector until the separate TTL expired.
  2. `_ai_test_models_action` always called `test_snapshot.load_snapshot()`
     (a durable `bot_settings` read) even when `_last_test_payload` already
     held the latest in-memory results from a completed Model Testing run.
- Fix: removed `_MODEL_CATALOGS`; `_model_choices` and `_model_catalog_status`
  read the authoritative shared `model_discovery` cache and its recorded
  status/source, and `reset_model_catalog_cache` clears that shared cache.
  `_ai_test_models_action` renders `_last_test_payload` when it has results and
  only loads the snapshot on a cold process. No additional polling, duplicate
  cache, or second model registry was introduced; newly eligible models appear
  after the normal in-memory cache refresh/run.

### F.4 Validation

- Focused suites (new regression file plus editor, routing, Automatic
  Fallback contract, selector catalog, model tester snapshot/grid, repository,
  automatic fallback): **186 passed**.
- Broader suite: 8,586 passed, 27 skipped; the only 5 failures were in
  `tests/test_egress_attribution.py` from the environment's unpinned httpx
  0.29.0 JSON spacing, and that file passes **55 passed** when httpx 0.27.0 is
  used.
- `python3 -m compileall -q backend tests`: exit 0; `git diff --check`: exit 0.
- Limits: no live Telegram session, provider call, production Model Testing
  pool inspection, or deployment was performed; tests use real handlers with
  in-memory repositories, scripted/fake clients, and patched provider
  boundaries.

## G. Per-chat AI interaction modes (2026-12-20)

Inspected baseline: `origin/main`
`c7b03896ae8473dbeff3c5effc8a5a67cf4557ba` (clean worktree, HEAD equal to
origin/main before edits). No Notion page was available in the workspace, so
the implementation follows the task requirements and source inspection.

### G.1 Findings and constraints

- `_execute_ai` in `backend/bot/handlers/ai_unified.py` owns the request
  lifecycle and calls the existing delivery layer (`deliver_response` /
  `deliver_single_message`) after the engine runs; Edit mode edits the
  original event message in place.
- The Helper Bot (`backend/helper/client.py`) is a separate optional client.
  It owns only messages it sends; it cannot edit/delete Self-Bot messages.
  Helper callbacks pass through the existing `panels.register_callback_handlers`
  router, which requires owner admission and a lifecycle session matching the
  clicked `(chat_id, message_id)` (or inline message id).
- Durable settings use the existing `bot_settings` JSON document helpers
  (`db_client.settings_document_state` / `settings_document_write`); no new
  table or schema change was needed. `DATABASE_ARCHITECTURE.md` was not changed.
- Helper Bot message edits must use the Helper client (not the self client
  editor) and raw answer text must not be re-styled by the panel renderer;
  helper views are rendered directly through `helper.edit_message`.

### G.2 Implementation

- `chat_modes.py`: global default + per-chat overrides in
  `ai_chat_interaction_mode:v1`; default `edit`; `inherit` clears an override;
  invalid/unreadable store fails closed and refuses writes; no configured-chat
  count cap; boot preload in `runtime/supervisor.py`.
- `chat_interaction.py`: bounded request registry in
  `ai_chat_interaction_requests:v1`; Replace sequence is register (write the
  full prompt) → send Helper placeholder with prompt excerpt → persist Helper
  handoff → delete exact original via self client. Registration or placeholder
  failure returns no handle and leaves the original untouched for Edit
  fallback. Final Helper edit/send failure falls back to a self-client message
  so the answer is not lost; the placeholder/registry keeps the prompt. Hybrid
  keeps the original and normal new reply message, then best-effort sends a
  Helper companion; companion failure never affects the answer. Source buttons
  are extracted only from real `web_search`/`web_fetch` result records and
  stored with the request; callback modes/sources/answer/dismiss validate
  exact clicked chat, owner, request id, and closed state, and are idempotent.
- `delivery.py`: added `DeliveryResult.message_ids`, public
  `render_answer_chunks`, and `preserve_request` reply delivery; Edit-mode
  behavior/signatures remain unchanged.
- `ai_unified.py`: snapshots effective mode once at request start; Replace
  routes status/thinking/success/failure through the Helper handle and never
  edits the original; Hybrid skips original edits and delivers new reply
  message(s) via `preserve_request=True`, then companion; Edit keeps existing
  calls. ReplyResolver registers the actual delivered message id.
- `ai_chat_mode.py` + `ai.py`: AI Settings shows default/override count and an
  `Interaction mode` button; current-chat switch happens immediately; manage
  view paginates all configured chats; registered through existing panel,
  inline-builder, and action registries in `router.py`.
- `helper/lifecycle.py`: `attach_external_session` / `detach_session` attach
  Helper-owned response messages to the existing callback session table without
  adding a timer, client, scheduler, executor, or update loop.

### G.3 Validation

- `tests/test_chat_interaction_modes.py`: **26 passed**.
- Focused/regression batch (15 files): **497 passed**.
- Full suite `.venv/bin/python -m pytest -q --asyncio-mode=auto`:
  **8,718 passed, 27 skipped** in **204.78s** (exit 0).
- `.venv/bin/python -m compileall -q backend tests`: exit 0.
- `git diff --check`: exit 0.

### G.4 Limits / unverified live behavior

- No real Telegram session, Helper Bot startup, group/supergroup permission
  check, message deletion, or Render deployment was run. Tests use fake
  self/Helper clients, in-memory `bot_settings` documents, and a fake engine.
- A real Helper Bot needs the owner to have started it for private chats and
  needs membership/send/edit/delete rights in groups; it cannot delete or edit
  Self-Bot messages, so original deletion relies on the self account's rights.
- The Notion design page named in the task was not available; requirements were
taken from the user task and verified source behavior.

## H. AI Replace mode presentation fix (2026-12-25)

### H.1 Observed problem and root causes

Live Telegram showed the Helper message still at "Working..." with a vertical
keyboard while the actual search answer appeared as a separate message.
Source inspection found the causes:

The merged baseline (`origin/main` `a133a75`, following `cc38d4c`) already
sent the Working message through `inline_engine.trigger` and edited it through
the self client. The remaining causes of the observed live behavior were:

- `ReplaceRequestHandle.deliver_success` called
  `render_replace_answer_chunks(user_message, response_text)` and
  `_deliver_texts` edited only `chunks[0]` into the inline message while
  sending every `chunk in chunks[1:]` through `_send_self_fallback` as NEW
  self-client messages. A long search answer therefore left the Working inline
  message on the first part (or "Working..." when the in-place edit failed) and
  posted the remaining result separately. If the final in-place self edit
  failed, `_send_self_fallback` also sent the answer as a separate message and
  left the Working message untouched.
- Sources were never part of the final Replace message body; only a separate
  Sources view listed them, and the main keyboard tried to expose source URLs
  directly.
- `reply_answer_rows` called `builder.add_url(...)` for each source and
  `builder.add_row(...)` for every control; `InlinePanelBuilder.add_url` and
  `add_row` each append a one-button row, producing a stack of full-width
  buttons.
- `deliver_success` had no single-message fitting path, so there was no way to
  keep an oversized answer plus source references inside one Telegram message.

### H.2 Fix (merged with `origin/main` `a133a75`)

- Kept the existing `ai_replace` inline builder and inline-query flow
  (`inline_engine.trigger(self_client, chat_id, "ai_replace:<request_id>")`).
  The Working inline result already carries the final compact keyboard; the
  SAME inline message (same chat/message id) is edited in place through the
  self client `edit_message(chat_id, message_id, text)` without buttons so
  Telegram keeps the Helper inline keyboard.
- `ReplaceRequestHandle._deliver_texts` now edits exactly ONE final text into
  the Working message and has no chunk loop or extra-message delivery. Sources
  are included in the final message body alongside the answer.
- `delivery.render_answer_message(..., replace=True)` renders the final Replace
  text with the EXACT existing Replace quoted-question connector layout
  (`_replace_question_block` / `_replace_connector` / `_replace_answer_block`:
  ZWNJ+RLM isolation, directional `┘─`/`└─` elbow, `└`/`┘` marks, shared
  normalization and durable provenance) without splitting. The Working state
  keeps `format_replace_status`; Edit/standard presentation is unchanged.
- `chat_interaction.build_single_message_text` fits answer + appended
  `Sources` block inside `delivery.SAFE_LIMIT` (4000 UTF-16 units). If too long
  it first asks the active provider (`engine.provider_manager.chat`) for a
  summary preserving the main answer and important findings, keeps the source
  block, then falls back to deterministic whole-line/sentence extractive
  summarization (first units = main answer, bullets prioritized, `…` marker);
  it never splits into extra messages or blindly cuts characters.
- `reply_answer_rows` now emits two compact rows: row 1
  `[Sources] [Continue Search] [Answer Is Wrong]`, row 2
  `[Chat mode] [Dismiss]`. Continue Search / Answer Is Wrong views also use one
  compact 3-button row. Main answer rows carry no URL buttons; the paginated
  Sources view exposes real stored `web_search`/`web_fetch` URLs.
- Existing callback behavior is preserved: `ai_reply_sources`,
  `ai_reply_view`, `ai_reply_set_mode`, `ai_reply_close`, `ai_reply_continue`,
  `ai_reply_wrong` still validate owner, click chat, request id, final message
  id and closed state and edit the same message through the callback event's
  inline edit path. Direct fallback without an event edits Replace inline
  messages through the self client and Hybrid companion messages through the
  Helper Bot. Dismiss/failed-handoff cleanup uses the matching owner principal.
- Hybrid companion keeps the compact keyboard and records the actual delivered
  reply message id in `answer_message_id` (passed by `ai_unified.py`);
  `deliver_success` receives `engine=engine` for provider summarization.
- Fallbacks preserved: registration/inline-send failure keeps the original and
  falls back to Edit; handoff write failure deletes the Working inline message
  and keeps the original; only an in-place final edit failure uses the
  failure-only self-client fallback send, with the prompt kept in the registry.
- Merge preserved unrelated remote work unchanged (`backend/ai/content_language.py`,
  `backend/bot/handlers/ai.py`, `backend/db/client.py`,
  `backend/runtime/supervisor.py` and the Helper peer resolution/logging
  fixes); no history rewrite.

### H.3 Validation

- `tests/test_chat_interaction_modes.py`: **43 passed** (covers the merged
  remote suite plus new tests for compact 3+2 keyboard rows, single in-place
  edit path with no separate final message, exact RTL layout + sources,
  provider-summarized and deterministic-fallback long answers within one
  message, callbacks/reload/Hybrid integration).
- Focused/regression batch (6 files: chat interaction, AI presentation
  redesign, save reply panel edit, save success panel, delete panel ownership,
  task wizard bridge): **192 passed**.
- Full suite `.venv/bin/python -m pytest -q --asyncio-mode=auto`: **8,735
  passed, 27 skipped** in **204.09s** (exit 0).
- `compileall` and `git diff --check`: verified after final edits; no live
  Telegram verification was performed.

## I. Live Replace-mode edit failure: Helper inline identity (2026-12-25 follow-up)

### I.1 Cause proven from API/code

- The Working Replace message is sent through `sendInlineBotResult` by the self
  client, so it is a via-bot inline message. Telethon's `types.Message` has no
  `inline_message_id`; chat + message id are not the bot's edit handle. The
  self-client `edit_message(chat_id, message_id, text)` path therefore failed
  (Telegram `messages.editMessage` error list includes `403 INLINE_BOT_REQUIRED`;
  Telethon maps it to `InlineBotRequiredError`), and the old failure-only
  fallback sent the final answer separately while the Working message stayed.
- The Helper Bot must use `messages.editInlineBotMessage` with the
  `InputBotInlineMessageID` Telegram issues. That id arrives in
  `updateBotInlineSend.msg_id` (only because the result has an inline keyboard;
  requires `/setinlinefeedback` for the bot) and in inline callback queries.
- No live Telegram session was available in this environment, so the exact RPC
  error text from the user's deployment was not captured; new logging records
  the RPC code/error on any next live failure.

### I.2 Implementation

- `backend/helper/inline_engine.py`: raw `UpdateBotInlineSend` handler on the
  Helper Bot; exact query + owner waiters registered before the click;
  validation of `user_id`, query and present `msg_id`; pack/unpack for legacy
  `InputBotInlineMessageID` and `InputBotInlineMessageID64`; message-id helper.
- `backend/ai/chat_interaction.py`: capture/validate the inline id against the
  sent message id; persist `inline_message_id` on the request record; status,
  final and failure edits use `helper.edit_message(inline_id, ...)` with no
  buttons on status/final to keep the 3+2 keyboard; direct callback views also
  edit through the Helper inline id; callback queries refresh/persist the id
  when it names the exact message. Missing/mismatched id deletes the Working
  inline message, keeps the original and falls back to Edit. No self-client
  edit and no separate final-message fallback remain; a failed Helper edit
  keeps the answer in the registry and the Working keyboard callbacks can still
  surface it. RPCError logging adds actual RPC code/error.

### I.3 Validation

- `tests/test_chat_interaction_modes.py`: **52 passed**.
- Full suite `.venv/bin/python -m pytest -q --asyncio-mode=auto`: **8,744
  passed, 27 skipped** in **222.62s** (exit 0).
- `compileall -q backend tests` and `git diff --check`: exit 0.
- Live Telegram verification (including Helper inline feedback setting and a
  real `editInlineBotMessage`) was not possible here.

## J. Replace inline keyboard disappearing after first tool call (2026-12-25 follow-up)

### J.1 Which edit removed it and why

- Tool execution calls `status_callback(label)` (`backend/ai/tools/executor.py`);
  in Replace mode this calls `ReplaceRequestHandle.status()`.
- `status()` called `_edit_inline_message` without rows, which sent
  `buttons=_built_buttons([]) or None` = `None`. Telethon's inline-message edit
  calls `build_reply_markup(None)` -> `None` and builds
  `EditInlineBotMessageRequest` with `reply_markup=None` (no markup flag).
  Telegram removes the inline keyboard when the edit carries no reply_markup.
- The final/failure edit in `_deliver_texts` also omitted rows (previous
  commit had dropped `reply_answer_rows`), so it would also lose the keyboard.
  Callback views via `event.edit` passed explicit buttons.
- Verified with Telethon: `build_reply_markup(None)` returns `None`, while
  `build_reply_markup(_built_buttons(reply_answer_rows(record)))` returns a
  `ReplyInlineMarkup` with rows `[3, 2]`.

### J.2 Fix

- `backend/ai/chat_interaction.py`: `_edit_inline_message` now requires explicit
  `rows` and sends the built buttons (`ReplyInlineMarkup` from Telethon) on
  every edit; an empty keyboard is refused and logged (`exc=EmptyInlineKeyboard`)
  rather than sent without markup. `ReplaceRequestHandle.status()` passes
  `reply_answer_rows(current record)` for every progress/search/summarization
  status edit; `_deliver_texts` passes `reply_answer_rows(record)` for final and
  failure edits; direct callback edits pass the view's own rows; event callback
  views and Dismiss deletion are unchanged. Same inline ID, RTL layout, sources
  and ownership validation are preserved.

### J.3 Validation

- `tests/test_chat_interaction_modes.py`: **54 passed** (new tests cover three
  consecutive progress edits plus final delivery with keyboard checks and
  callbacks, and a full `_execute_ai` run with four progress edits followed by
  a summarized long answer on the same message).
- Full suite `.venv/bin/python -m pytest -q --asyncio-mode=auto`: **8,746
  passed, 27 skipped** in **207.09s** (exit 0).
- `compileall -q backend tests` and `git diff --check`: exit 0.
- Live Telegram verification was not possible here.

## K. Continue Search / Answer Is Wrong callback failure (2026-12-25)

### K.1 Button trace and proven root cause

- **Continue Search**: final keyboard data is
  `action:ai_reply_continue:<rid>` (`reply_answer_rows`). Router
  `_handle_action` passes `extra="<rid>"` to `_ai_reply_continue_action`.
  That handler called `_parse_request_extra(extra, with_value=True)`; the helper
  requires `request_id:value` and returned `(None, "")` for a lone request id.
  The handler returned before request lookup/ownership validation, status edit,
  AI execution and final inline edit. Even with parsing fixed, the old
  `continue_reply_search` only called `reply_continue_view`, which asked the
  user to send a new message and never invoked the AI engine.
- **Answer Is Wrong**: final keyboard data is
  `action:ai_reply_wrong:<rid>`. It failed at the same payload parser and had
  the same early return. Its old `mark_reply_wrong` only rendered
  `reply_wrong_view` asking for a new correction message; no correction request
  or in-place answer replacement existed.
- **Evidence gap in old tests**: callback tests called the action handlers with
  `f"{rid}:"` (trailing colon), a payload the real keyboard never emits. The new
  regressions read the actual button data from the delivered final keyboard and
  send it through the registered callback router.
- **Related finding**: `ai_reply_close` also used the value-requiring parser for
  `action:ai_reply_close:<rid>`; fixed with the same one-argument request-id
  parsing so Dismiss remains functional.

### K.2 Fix behavior

- `ai_chat_mode.py` one-argument actions accept the actual `<rid>` payload and
  pass the existing engine; the callback gate still acknowledges first.
- `chat_interaction.py` runs Continue Search and Answer Is Wrong through the
  existing `engine.execute` pipeline (Dispatcher, ToolRegistry, ToolExecutor,
  config restore, concurrency limiter) in a guarded background task. Prompts
  include original question, previous answer and stored source URLs. Progress
  and final edits keep the same inline message and 3+2 keyboard; final text
  uses the shared Replace RTL renderer and preserves/merges real sources.
  Duplicate in-flight clicks are ignored with a log; closed/missing/expired
  requests show a safe notice with keyboard intact and never run AI. Failures
  restore the previous answer and log request/action/stage with exception type
  and sanitized trace only.
- Regression coverage in `tests/test_chat_interaction_modes.py` clicks the
  actual payloads through the real callback router and asserts acknowledgment
  order, AI request contents, same-message edit, keyboard, sources, no extra
  messages, duplicate/expired handling and safe failure logs.

### K.3 Verification limits

- No live Telegram callback click, Helper inline edit, or production
  provider/tool execution was verified. Focused tests prove application
  behavior against fakes only; remote live behavior remains unverified.

## M. Duplicate source removal and compact Sources separator (2026-12-25)

- **Root cause**: the model sometimes generated its own trailing source
  section (`Sources`, `منابع`, `منابع برای جزئیات بیشتر`) in the answer text.
  The renderer only controlled its own appended source block, so Default/Edit
  showed the model's raw list plus the compact source block, and Replace
  passed the model's list through in the answer body because only the old
  renderer source block was removed.
- **Fix**: `delivery.strip_source_sections` removes only a trailing section
  under a recognized source heading while keeping inline answer URLs and
  citations. Default/Edit calls it before normalization and appends the
  compact stored-source block with a visible `─────────` separator; with no
  stored sources neither separator nor section is added. Replace calls it in
  `build_single_message_text` for initial answers and both follow-ups, so no
  source section/list or “more in Sources” text appears in the body while
  stored records stay available through the Sources button.
- **Tests**: new regressions cover model-generated Persian and English source
  sections, inline URL preservation, Default/Edit separator and compact links,
  Replace initial and both follow-ups, same message and 3+2 keyboard, and
  Sources button retrieval.
- **Live gap**: no live Telegram verification of model output rendering or
  the separator/entities; fake events validate the emitted text, entities and
  offsets only.

## L. Source presentation by AI interaction mode (2026-12-25)

- **Inspected**: Replace's `_source_block` appended `Sources` and raw
  `title — URL` lines (with `+N more in Sources`) in
  `build_single_message_text`; Edit delivered only the answer text; Hybrid's
  companion carried the Sources button.
- **Replace fix**: source block removed from `build_single_message_text`;
  records stay on the request for the Sources view and follow-up prompts.
  Inline edits send `link_preview=False`/`no_webpage=True`; same message, RTL
  layout and 3+2 keyboard preserved.
- **Edit fix**: `_execute_ai` passes `extract_sources(result)` into
  `deliver_response`; delivery appends a compact Sources list of short
  title/domain labels with `MessageEntityTextUrl` links, hides raw URLs,
  suppresses previews and computes UTF-16 offsets on the final rendered text.
  Existing normalization/chunking is preserved; a near-limit answer gets one
  compact source message instead of truncation.
- **Hybrid**: inspected and intentionally left unchanged; sources remain in
  the companion Sources button.
- **Tests**: focused batch **395 passed**; full tracked suite **8,755 passed,
  27 skipped**; compileall and `git diff --check` exit 0.
- **Live gap**: no live Telegram client verified the rendered text links or
  preview suppression; fake events validate the emitted entities/offsets and
  `link_preview=False` flags only.
