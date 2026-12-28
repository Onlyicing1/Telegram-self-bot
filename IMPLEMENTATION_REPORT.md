# Implementation Report — Appearance Preview Restore + Video, Deep Save Bandwidth Exception (2026-12-28)

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS)

**Baseline:** `origin/main` `a133a75bd2b87e36151b6005b043186d5ceb3c50`

**Status:** Appearance image preview restored from the last pre-removal tree
(`d2343bf` removed it; `4115732` reconciled the removal with bandwidth work),
video previews added on the same architecture/lifecycle with two independent
delivery methods, and a narrow staged-bandwidth exception added for
user-initiated Deep Save to Saved Messages. Focused/regression checks pass
locally. Live Telegram verification was not performed. No database schema,
Supabase write, RLS, migration history, production data, secret, Render change,
deployment or manual restart was made.

## 1. Historical image implementation restored (only image-related parts)

Restored from `d2343bf^` (the last working pre-removal implementation), without
reverting either `d2343bf` or `4115732`:

- `backend/services/appearance_service.py` — image validation/upload/gallery,
  versioned image serving, JPEG/thumbnail renditions, image URL/Open Graph
  metadata, delivery state, panel-message replacement need calculation, and
  inline photo-result composition.
- `backend/bot/handlers/appearance.py` — restored Appearance UI, image gallery,
  upload input, select/toggle handlers and image preparation on the shared panel
  lifecycle.
- `backend/helper/inline_engine.py` — restored media-result fallback to the
  preserved text panel when Telegram rejects the composed photo result, plus
  narrow media-rejection classification.
- `backend/helper/panels.py` — restored delivery-state replacement/home-view
  handling so enabling/disabling/switching media replaces the panel through
  `PanelLifecycleManager.replace_panel` while preserving callback ownership and
  Helper Bot editing rules.
- `backend/helper/lifecycle.py` — restored the delivery-state hooks; preserved
  later external-session attachment/detachment work.
- `backend/bot/handlers/ai.py` — restored the media-caption-fit fallback for
  Test Modules results.
- `backend/bot/handlers/history.py` — restored media/video-aware panel text
  limit and delivery-state lookup.
- `backend/web/app.py` — restored `/appearance/preview/{version}` and
  `/appearance/image/{version}` routes before static/SPA mounting; preserved
  later egress middleware/optional-traffic controls.
- `backend/services/settings_service.py` — restored the two preview settings
  accessors, defaults and validators.
- Tests restored: `tests/test_appearance_delivery.py`,
  `tests/test_appearance_gallery.py`, `tests/test_appearance_image_cache.py`,
  `tests/test_appearance_ui.py`, `tests/test_panel_update_delivery.py`,
  `tests/test_history_panel.py`; the Appearance assertions in
  `tests/test_database_architecture_doc.py` were restored to the 21-accessor
  state while keeping the later migration counts.
- Documentation updated: `AGENTS.md`, `DATABASE_ARCHITECTURE.md`, `ROADMAP.md`.

## 2. Video preview architecture and delivery methods

Video support reuses the restored image state, gallery, validation,
replacement, cache, pending-input, Helper Bot, inline-result and lifecycle
infrastructure; no second client/listener/scheduler/loop/executor or schema was
added.

- **Storage/gallery:** videos live under the same `appearance/preview` prefix
  and share the bounded 10-item gallery; the existing key column selects an
  image or video. Videos are kept byte-for-byte (no silent transcode, resize,
  compression or duration/resolution limit; only Telegram's upload ceiling,
  `MAX_VIDEO_BYTES = 2 GiB`, applies). Bounded caches: 128 MiB video-byte
  budget, at most 8 retained document entries, with invalidation on selection/
  deletion/reset.
- **Method 1 — server-cache upload (`server_cache`, default):** reads the
  already-served Storage bytes into the bounded server cache and uploads them
  directly to the Helper Bot inline video result, reusing cached bytes and
  official `InputBotInlineResultDocument`/document attributes rather than
  downloading or re-uploading the same bytes again on repeated panel builds.
- **Method 2 — Telegram file-ID delivery (`telegram_file_id`):** saves the
  video to the owner's Saved Messages (user client), retains the saved message
  id and the Helper-Bot-scoped document reference, then builds the inline video
  result from that document. Saved messages that were migrated to the Helper
  Bot retain their owner-side message id; a stale/expired reference is resolved
  without re-uploading the bytes when the saved message still exists.
- `APPEARANCE_VIDEO_DELIVERY` selects the preferred method; if it fails the
  other method is tried, and if both fail the panel is answered with its
  preserved working TEXT panel (never an empty/broken panel). Media-result
  rejection invalidates the affected video delivery state.
- All video uploads go through the existing outbound governor/egress
  admission/large-transfer slot with `telegram_media` accounting; inline
  results use the existing Helper lifecycle, callback ownership validation and
  Helper-only edit rules.

## 3. Deep Save to Saved Messages bandwidth exception and retained limits

- Added the scoped `ACTION_DEEP_SAVE_SAVED_MESSAGES` classification and
  `deep_save_saved_messages_scope()` in
  `backend/services/outbound_bandwidth_service.py`. `execute_save` wraps
  single-item and album Deep Save (`_deep_save_one`/`_deep_save_album`) in that
  scope.
- Inside the scope only the user-initiated Deep Save pipeline to the owner's
  Saved Messages skips the staged percentage tiers (single saves and albums).
  Automatic media (`automatic_media_scope`) still takes precedence and remains
  blocked, and unrelated `storage_upload`, `provider_media`, `reupload`,
  `file_upload`, `media_forward` and other destinations remain subject to the
  staged policy.
- Every Deep Save upload still reserves/records bytes in the outbound bandwidth
  ledger under its existing `telegram_media` category and keeps attribution
  labels (`deep_save`/`album_member`).
- Retained unchanged: independent 4 GB monthly hard limit, daily limit,
  large-transfer concurrency slot, trusted/fail-closed measurement and
  accounting-failure denial. No monitoring was disabled and no limit changed
  globally.

## 4. Tests and actual results

- New `tests/test_appearance_video.py`: **16 passed** (validation, WebM metadata,
  gallery/UI, server-cache upload + cache reuse + single-flight, Saved Messages
  file-ID flow + bot-scoped document + refresh without re-upload, relay-failure
  fallback, all-failure text fallback, stale selection disable, video
  transition/failed replacement, lifecycle replacement state, media rejection
  classification, same-panel select action).
- New `tests/test_deep_save_bandwidth_exception.py`: **20 passed** (staged tiers
  50–90 exemption, automatic-media precedence, unrelated-action denial, ledger
  accounting, daily limit, 4 GB hard limit and reservation ceiling, fail-closed
  untrusted measurement/accounting, single save and album end-to-end, attribution
  labels).
- Updated `tests/test_save_album_view_once_progress.py` tests that previously
  asserted Deep Save refusal at staged thresholds now assert the narrow
  exemption while also proving ordinary bulk/single media stays denied.
- Focused/regression suite (30 test files covering Appearance, video, insertion/
  inline/panel/callback ownership, History panel, Save engine + albums + album
  view-once + metadata + semantics, bandwitdh governor/policy/egress/panel and
  database architecture doc): **855 passed** (exit 0, 3 unrelated deprecation
  warnings).
- `compileall -q backend tests`: passed (exit 0).
- `git diff --check`: passed (exit 0).

## 5. Remaining live Telegram/API verification gaps

- No live Telegram client/Helper Bot credentials were used here, so these are
  verified only by implementation and offline tests, not live delivery:
  - Helper Bot accepting `messages.UploadMediaRequest(peer=InputPeerEmpty(), …)`
    for the server-cache method;
  - owner Saved Messages → Helper Bot document relay/reference resolution for
    the file-ID method (including helper username/entity resolution);
  - real `file_reference` expiry/rotation, Saved Messages deletion/replacement,
    video inline-result rendering/playback and keyboard preservation in current
    Telegram clients;
  - live panel replacement transitions between text/image/video and caption
    limits across clients.
- No live Supabase/Render/bandwidth measurement was performed; limits and
  accounting behavior above are verified by the offline test suites and source
  review only.

---

# Implementation Report — Replace Mode Inline Flow and RTL Layout (2026-12-25)

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS)

**Baseline:** `origin/main` `99fe5c0cb4c02c8e00bb0afd7074a729c7ff5f8d`

**Status:** Replace mode switched to the existing Helper Bot inline menu flow,
rendered with the exact RTL connector layout and native inline buttons. Focused
checks pass locally. Live Telegram verification was not performed. No database
schema, Supabase write, RLS, migration history, production data, secret, Render
change, deployment or manual restart was made.

## 1. Replace now uses the working inline menu flow

- Direct Helper channel sending in Replace mode is removed. The Self-Bot issues
  the inline query through `backend.helper.inline_engine.trigger` for the
  registered `ai_replace:<request_id>` builder, clicks the first Helper result,
  and captures the resulting message's actual chat and message id. This is the
  same inline query/click mechanism every existing menu panel uses.
- The Helper Bot is the inline result's via_bot and owns the native inline
  keyboard. The Self-Bot deletes the original prompt only after the inline
  handoff succeeds and is persisted. Inline failure keeps the original prompt
  and falls back to normal Edit mode.
- Progress and final text edits use the Self-Bot on the inline message it sent,
  with no `buttons` argument, so the Helper Bot keyboard already attached by
  the inline result is preserved. No direct Helper channel send/edit is made
  for Replace.
- Callback views now edit through the callback event's existing Helper inline
  edit path instead of direct Helper channel edits. Ownership validation
  (`_record_allowed`: request id, owner, click chat, exact Helper message id,
  and rejection of the user's original message id) is unchanged. Dismiss deletes
  the inline message with the Self-Bot that sent it; Hybrid companion frames keep
  their Helper-owned transport.

## 2. Exact rendered layout and buttons

- Replace success renders the quoted-question connector layout:

  ```
  \u200c\u200f│ {user_question}\u2069
  \u200c\u200f│\u2069
  \u200c\u200f┘─ {ai_answer}\u2069
  ```

  The RTL lines use the exact ZWNJ + RLM anchor and PDI terminator. The
  question keeps every line, the connector stays `┘─` (never reversed), and the
  answer's paragraphs, lists and line breaks are preserved with four-space
  continuation indentation and RTL-safe marks on every line. The shared
  markdown list/quote/heading renderer no longer consumes a preceding blank
  line, so paragraph-to-list breaks survive.
- The inline result attaches native Telegram inline keyboard buttons to the
  same message: `Sources`, `Continue Search`, and `Answer Is Wrong`, bound to
  the existing `ai_reply_*` callback actions and request ownership validation.
- The existing Edit/Hybrid presentation formatter is untouched.

## 3. Files changed

- `backend/ai/chat_interaction.py` (inline query/click handoff, Self-Bot text
  edits and dismiss, callback event edits, exact Replace panel rendering)
- `backend/ai/tools/delivery.py` (`format_replace_status`,
  `render_replace_answer_chunks`, paragraph/list break preservation)
- `backend/bot/handlers/ai_chat_mode.py` (`ai_replace` inline builder, callback
  event wiring)
- `tests/test_chat_interaction_modes.py` (inline-flow fakes and updated/added
  regression tests, including exact RTL layout and multiline Persian output)
- `IMPLEMENTATION_REPORT.md` (this section)

## 4. Checks

- `tests/test_chat_interaction_modes.py`, `tests/test_language_contract.py`,
  `tests/test_ai_presentation_redesign.py`, `tests/test_ai_provenance.py`,
  `tests/test_09_reply_to_ai.py`, `tests/test_helper_callback_receipt.py`,
  `tests/test_save_reply_panel_edit.py`, `tests/test_callback_latency_burst.py`:
  **246 passed** (exit 0).
- `compileall -q backend tests` and `git diff --check`: pass.
- No live Telegram check was performed in this workspace; the rendered text
  and keyboard rows are verified through the actual inline builder and
  callback handlers in tests, not a live client.

---

# Implementation Report — Replace Interaction Flow Fix (2026-12-24)

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS)

**Baseline:** `origin/main` `f1ba9236d076c19f691fb8098b77239a4d81d59e`

**Status:** Replace interaction flow fixed locally, tested and documented. No
database schema, Supabase write, RLS, migration history, production data,
secret, Render change, deployment or manual restart was made. Live Telegram
verification was not performed.

## 0. Replace interaction flow fix (this change)

- Peer resolution was necessary but not sufficient. The flow still had two
  Helper messages: it sent a placeholder, then sent a second final Helper
  message and deleted the placeholder. The session and buttons bound to the
  later message, so the newly created Helper message was not the single
  interaction surface. The placeholder was also not tracked by the session
  registry at creation time.
- The flow now creates ONE new Helper message through the Helper Bot client,
  captures its actual `chat_id` and `message_id`, binds the interaction
  session to that exact message immediately, and uses that message for every
  progress edit and for the final response edit. `Sources`,
  `Continue Search`, and `Answer Is Wrong` are attached to that same final
  Helper message.
- The original user command is deleted by the Self-Bot only after the Helper
  handoff succeeds and is persisted. Helper sending failure keeps the original
  command and falls back to normal Edit mode.
- Ownership guards keep the user's original `message_id` separate from the
  Helper message id: Helper sends reject a result that reuses the user id,
  helper-message lists filter it out, and callbacks reject the user's original
  id even in the correct chat. Helper edits and deletes use only the captured
  Helper coordinates; the Self-Bot deletes the original command.
- Successful Helper sends log ids only (`request`, `stage`, actual `chat` and
  `msg`, `peer_kind`), and handoff logs `helper_msg` and `user_msg` separately,
  so a live check can confirm the new Helper message exists before callbacks
  are investigated. No prompt, message content, credentials or exception text
  is logged.
- Peer handling now also covers marked basic-group and user ids. Telegram's
  zero access hash rule for bots is used for channels/supergroups and users
  without a cached access hash.
- Regression tests cover distinct user and Helper message ids, session binding
  at handoff, final edits on the Helper message, callback rejection of the user
  id, reuse of the user id by a Helper result falling back to Edit, and safe
  failure logs. Focused suites `tests/test_chat_interaction_modes.py` and
  `tests/test_language_contract.py`: **73 passed** (exit 0);
  `compileall -q backend tests` and `git diff --check` pass.

---

# Implementation Report — Live Helper Replace Failure Fix (2026-12-24)

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS)

**Baseline:** `origin/main` `2cefe45b8b6ebcd38f26e8aa266120f5618ac8d6`

**Status:** root cause fixed locally, tested, and documented. No database
schema, Supabase write, RLS, migration history, production data, secret,
Render change, deployment, or manual restart was made. Live Telegram
verification was not performed.

## 1. Live failure and exact root cause

Live Render evidence:

- `AI_CHAT_MODE chat=-1003519098524 override=replace`
- `[AI_INTERACTION] helper send failed: ValueError`
- `AI_RESPONSE_SEND_START/END` then delivered through Self-Bot; neither the
  original prompt deletion nor a new Helper final message with buttons occurred.

Trace of the current code:

- `_execute_ai` resolved the chat snapshot as `replace` and called
  `chat_interaction.begin_replace_request` before starting the AI request.
- `begin_replace_request` registered the prompt record, then called
  `_send_helper_message(chat_id=-1003519098524, ...)` for the Helper placeholder.
- `_send_helper_message` passed the raw marked supergroup id to
  `helper.send_message(chat_id, ...)`. The Helper Bot is a bot account using a
  Telethon `StringSession`, which persists no entities. Telethon's
  `get_input_entity` therefore tried `channels.GetChannels` for a PeerChannel
  without a local access hash, got no usable channel, and raised
  `ValueError` (`Could not find the input entity for PeerChannel`).
- `_send_helper_message` caught that `ValueError`, logged only its type, and
  returned `None`; `begin_replace_request` marked the record failed and
  returned `None`. `_execute_ai` then fell back to Edit mode, so the AI
  request still succeeded and Self-Bot edited the original prompt in place.
- The failure was in Helper peer resolution during placeholder send, not in
  Supabase or another connection. The same raw-id peer problem also affected
  Helper `edit_message` and `delete_messages` for supergroups.

## 2. Fix

- `backend/ai/chat_interaction.py::_helper_peer` converts marked channel /
  supergroup ids (`-100...`) to an explicit `InputPeerChannel(channel_id,
  access_hash=0)` and passes that peer to every Helper `send_message`,
  `edit_message`, and `delete_messages` call. Telegram's peer contract uses
  the zero access hash for bots without a locally cached access hash; access
  hashes from the Self-Bot session are account-bound and are not reused for
  the Helper Bot. Basic groups and private-chat user ids keep their existing
  Telethon resolution path.
- Added `_sanitized_traceback` and `_log_stage_failure`: failure logs now carry
  the request id, handoff stage, exception type, exception-type chain, and a
  bounded frame-only traceback (`file.py:line:function`). They never log
  exception messages, credentials, session strings, or message contents.
  Stages cover registry load, registration, peer resolution, placeholder
  send, handoff persist/cleanup, original delete, final Helper send/edit,
  final-id persist, placeholder delete, status edits, extra chunks, fallback
  send/edit, session attach, hybrid companion, and callback view edits/dismiss.
- Replace ordering, ownership and fallback safety are unchanged: register →
  send Helper placeholder → persist handoff → delete original prompt only
  after a successful handoff; on success the final answer is a NEW Helper
  message with `Sources`, `Continue Search`, and `Answer Is Wrong` bound to
  that exact `final_message_id`; the placeholder is deleted only after the
  final send and final-id persistence. Helper failure keeps the original and
  preserves the Edit/self fallback.
- Settings persistence was not changed: interaction mode still uses
  `ai_chat_interaction_mode:v1` and content language uses
  `ai_content_language:v1` through the existing `bot_settings` document
  helpers. No schema, RLS, migration history, or production data was touched.

## 3. Files changed

- `backend/ai/chat_interaction.py` (peer resolution for Helper RPCs; safe
  request/stage/trace logging across handoff stages)
- `tests/test_chat_interaction_modes.py` (Telethon-like fake peer failure;
  4 new regression tests)
- `IMPLEMENTATION_REPORT.md` (this section)

## 4. Tests and exact results

- Telethon check: `TelegramClient(StringSession(), ...).get_input_entity(
  InputPeerChannel(3519098524, access_hash=0))` returns the input peer without
  a network call; the raw marked id fails without an entity cache.
- Focused suites `tests/test_chat_interaction_modes.py` and
  `tests/test_language_contract.py`: **70 passed** (exit 0). Includes the new
  regression tests:
  - live supergroup `-1003519098524` Replace end to end through a fake that
    raises Telethon's `ValueError` for raw channel ids; placeholder and final
    Helper sends, edits and deletes all use `InputPeerChannel(3519098524, 0)`;
    original prompt deleted; final Helper message differs from the placeholder
    and carries Sources / Continue Search / Answer Is Wrong; exact chat and
    message callback validation still rejects wrong chat and the old
    placeholder id.
  - helper failure log contains request id, `stage=placeholder_send`,
    `exc=ValueError`, `peer_kind=channel_zero_hash`, and sanitized frames, and
    contains neither the injected secret nor the prompt text/exception text.
  - final Helper send failure logs `stage=final_helper_send` with the same
    request id and keeps the placeholder and registry prompt.
  - peer-resolution failure logs `stage=helper_peer_resolve` without logging
    the exception message or message body.
- Settings persistence verified separately by the existing focused tests in
  the same suites (chat mode document reload/override/inherit/fail-closed,
  content language reload/settings action/write failure, startup restore, and
  configured-Supabase fail-closed). **No Supabase schema/RLS/migration/data
  change was made.**

## 5. Remaining live checks (not performed here)

- Deploy and send a real AI request in chat `-1003519098524` with Replace
  enabled. Verify the Helper Bot can resolve/send in that supergroup with its
  zero-hash peer: the Helper Bot must be a member with send permission (and
  the owner's account must have delete permission for the original prompt).
  If membership or permission is missing, the new log will show the actual
  Telegram RPC exception type/trace and the safe Edit fallback remains.
- Confirm the live Helper message shows `Sources`, `Continue Search`, and
  `Answer Is Wrong` on that exact message, that the original prompt is deleted
  only after the Helper placeholder exists, and that callbacks still reject
  wrong chat/message/owner.
- Confirm the saved interaction mode and content language survive a real
  restart and that automatic summary language remains as stored.
- No deployment or live Telegram/Supabase check was run from this workspace.

---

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
