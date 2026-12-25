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

- `chat_interaction.py` sent the Working placeholder as a direct Helper Bot
  message (`helper.send_message`) and tried to edit it with
  `helper.edit_message(chat_id, message_id)`; when that final edit was refused
  the code fell back to `_send_helper_message`, which posts the answer as a NEW
  message and leaves the Working message behind. Any multi-chunk response was
  additionally sent as extra messages (`chunks[1:]`).
- `reply_answer_text`/`_deliver_texts` used the chunked delivery renderer, so an
  oversized response (for example a long search result) could split across
  messages instead of fitting one message.
- `reply_answer_rows` called `builder.add_url(...)` for each source and
  `builder.add_row(...)` for every control; `InlinePanelBuilder.add_url` and
  `add_row` each append a one-button row, producing a stack of full-width
  buttons.
- The Helper Bot cannot edit messages sent through its inline result after the
  fact without an inline callback identifier, while the owner's own account
  can edit its own inline message text (chat/message id) and the Helper Bot
  can replace the keyboard through the inline callback edit. Separate direct
  send/edit paths did not use the existing inline query/menu flow at all.

### H.2 Fix

- Registered an `ai_reply` inline builder (`backend/bot/handlers/ai_chat_mode.py`)
  and send the Working message through `inline_engine.trigger(self_client,
  chat_id, "ai_reply:<request_id>")` — the same inline-query flow panels use.
  The initial inline result already carries the final compact keyboard, so the
  same message can keep its keyboard through in-place text edits.
- `chat_interaction.py` now edits the SAME message for status and final text
  through the self client (`edit_message(chat_id, message_id, text)`, no
  separate final message or chunk loop), includes source references in the
  final message body, and keeps the exact shared RTL presentation/connector
  layout via `delivery.render_answer_message`. Callback views edit through the
  Helper Bot's inline callback edit (`event.edit`), with transport-aware
  fallback; dismissal/failed handoff deletion uses the principal that owns the
  message (self client for inline messages, helper client for Hybrid direct
  companion messages).
- Keyboard: row 1 has `[Sources] [Continue Search] [Answer Is Wrong]` in one
  horizontal row; row 2 has `[Chat mode] [Dismiss]`. Source URL buttons live in
  the Sources subview (real stored web records only).
- Long responses: `build_single_message_text` renders answer + sources into one
  message within `delivery.SAFE_LIMIT`; when too long it first asks the active
  provider (`engine.provider_manager.chat`) to summarize while preserving the
  main answer and findings, appends guaranteed source references, and falls
  back to a deterministic whole-sentence/line extractive summary (never a
  blind character cut). It never splits into extra messages.
- New callbacks `ai_reply_continue` / `ai_reply_wrong` validate owner, click
  chat, request id, closed state and completed status, claim once per request
  (`followup_kind` in the existing request record), and send a reply-to-AI
  follow-up through the canonical outgoing-message AI flow. Hybrid companion
  records the actual delivered reply message id as `answer_message_id`.
- Fallbacks preserved: registration/inline-send failure keeps the original and
  falls back to Edit; handoff write failure deletes the Working inline message
  and keeps the original; only an in-place final edit failure uses the
  failure-only self-client send, and the prompt remains in the registry.

### H.3 Validation

- `tests/test_chat_interaction_modes.py`: **33 passed** (added tests for inline
  builder/Working result, exact Working message edit id and no separate final
  message, compact 3+2 button rows, RTL connector + source inclusion,
  provider-summarized and deterministic-fallback long answers within one
  message, follow-up validation/idempotency, and updated Replace/Hybrid tests).
- Focused/regression batch (6 files: chat interaction, AI presentation
  redesign, save reply panel edit, save success panel, delete panel ownership,
  task wizard bridge): **182 passed**.
- Full suite `.venv/bin/python -m pytest -q --asyncio-mode=auto`: **8,725
  passed, 27 skipped** in **213.72s** (exit 0).
- `compileall` and `git diff --check`: see report below; no live Telegram
  verification was performed.
