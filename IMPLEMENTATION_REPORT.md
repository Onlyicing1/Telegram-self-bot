# Implementation Report — Appearance Preview Staged-Bandwidth Fix (2026-12-28)

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS)

**Baseline:** `origin/main` `67cb9ae988130d02891694692284ef5941b1810c` (forward commit, no history rewrite)

**Status:** Implemented and verified with local tests. Live Telegram/Render/Supabase verification was not performed.

## 1. Proven root cause

The production log `appearance: video upload failed: OutboundBandwidthPolicyError` came from the gallery upload catch in `backend/services/appearance_service.py::install_video`.

The upload path was:

1. The owner's `Upload another video` flow entered the existing Helper Bot pending-input handler `backend/bot/handlers/appearance.py::_video_input`.
2. `_video_input` called `appearance_service.install_video(data, declared_mime)` after the bounded download.
3. `install_video` called `outbound_bandwidth_service.ensure_action_allowed(ACTION_STORAGE_UPLOAD, len(data))`, then `_upload_sync` would call `reserve_outbound_bytes_sync("storage_upload", len(data))` before Supabase Storage received bytes.
4. `classify_outbound_action("storage_upload")` returns `ACTION_STORAGE_UPLOAD`, whose `_ACTION_MIN_TIER` entry is `POLICY_NONESSENTIAL_UPLOAD_PCT` (80).
5. In the production snapshot `OUTBOUND_POLICY_SNAPSHOT tier=90 effective=3634990957 ... trusted=true partial=false`, `_assert_policy_allows` evaluated `tier >= minimum` (`90 >= 80`) and raised `OutboundBandwidthPolicyError` for action `storage_upload`. The Storage upload never ran, so no video bytes reached Telegram; this matches `telegram_media_payload_out=0`.

The same staged policy also denied the later Telegram video-delivery upload: `telegram_media` classifies as `ACTION_SINGLE_MEDIA` with minimum tier `POLICY_STRICT_TEXT_ONLY_PCT` (90).

## 2. Fix and why its scope is narrow

- `backend/services/outbound_bandwidth_service.py` adds `ACTION_APPEARANCE_PREVIEW` and `appearance_preview_scope()`, reusing the same scoped-policy pattern as `deep_save_saved_messages_scope()` (one shared context-scope mechanism, no parallel policy authority).
- Inside that scope only `storage_upload` / `ACTION_STORAGE_UPLOAD` and `telegram_media` / `ACTION_SINGLE_MEDIA` remap to `ACTION_APPEARANCE_PREVIEW` and skip the staged percentage tiers. Outside the scope every class keeps its normal policy. Automatic-media scope still takes precedence. Unrelated provider, reupload, file upload, forward, bulk, album and automatic categories stay denied even inside the scope. `ACTION_APPEARANCE_PREVIEW` itself is resolved only inside the scope.
- `_assert_policy_allows` runs the independent 4 GB hard-limit and trusted-measurement checks before the staged-tier bypass. Reservations still record the real bytes under `storage_upload` / `telegram_media`; daily limits, accounting write/confirmation, large-transfer slots and fail-closed behavior are unchanged.
- `backend/services/appearance_service.py` wraps `install_image`/`install_video` gallery Storage uploads and `_reserve_and_admit_video_upload` (used by both `server_cache` and `telegram_file_id` delivery) in `appearance_preview_scope()`. A bounded notice helper reports hard-limit, daily-limit, unverifiable-measurement, accounting-unavailable and policy refusals accurately without mutating the gallery or selection. The fallback to a working text panel on video-delivery failure is preserved.
- No schema/SQL change, no Render configuration/environment change, no new client/listener/scheduler/loop/executor, no global limit change.

## 3. Test results (actual)

- `tests/test_appearance_video.py` expanded with the 90% tier image/video upload, both video delivery methods, fallback, narrow-scope, retained hard/daily limit, untrusted/partial measurement, accounting failure and large-transfer concurrency tests.
- Focused suites (`tests/test_appearance_video.py`, all Appearance suites, `tests/test_deep_save_bandwidth_exception.py`, outbound bandwidth policy/governor/governance/concurrency, egress emergency, bandwidth panel and Save album progress): **461 passed** (exit 0).
- Broader related regression suite (30 files: Appearance/panel/inline/helper, bandwidth/egress, Save engine/albums/v2/metadata/progress/status): **1025 passed** (exit 0).
- `compileall -q backend tests` and `git diff --check`: passed (exit 0).

## 4. Remaining limitations

- No live Telegram, Render or Supabase verification was performed: after deploy, retry `Upload another video` while the service is near the 90% tier and confirm the Storage upload, Helper Bot upload request, both delivery methods, rendering and actionable error messages; confirm the Render egress report and real production bandwidth accounting.

---

# Implementation Report — Appearance Preview Restore + Video, Deep Save Bandwidth Exception (2026-12-28)

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS)

**Baseline:** `origin/main` `a133a75bd2b87e36151b6005b043186d5ceb3c50`, merged forward with latest `origin/main` `50a4ae71a3dbafdc17b2a19bf06c959e06fb93f0` (no history rewrite)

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
- **Direct Helper upload only:** selection/update (or an explicit retry)
  reads the already-served Storage bytes into the bounded server cache and
  uploads them directly with the Helper Bot via
  `messages.UploadMediaRequest(peer=InputPeerEmpty(), media=InputMediaUploadedDocument(...))`,
  which creates no chat message. The resulting Helper-owned `InputDocument`
  (id, access hash, file reference) is persisted in the existing
  `bot_settings` JSON document `appearance_media_refs:v1`; only that Helper
  reference is stored.
- **Panel attachment:** `apply_to_inline_results` composes the cached Helper
  document into `InputBotInlineResultDocument(type="video", document=...,
  send_message=InputBotInlineMessageMediaAuto(message=caption,
  reply_markup=...))`, so the video and the existing panel keyboard/callbacks
  belong to the same message in the originating chat. Repeated Menu opens reuse
  the cached reference and existing panel without downloading, uploading or
  sending media.
- **Failure handling:** Saved Messages is never used (no owner-client send,
  forward, relay or persisted saved-message id). Missing, expired or refused
  references are never silently delivered as a plain text panel: the panel
  keeps its keyboard and carries a bounded "Video preview is not attached"
  notice. Media rejection invalidates the delivery state and schedules one
  bounded direct-upload refresh outside the inline-query window; the refresh
  creates no chat message.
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
- Restored `tests/test_appearance_delivery.py` now picks the real
  `_inline_router` handler from the current registration (which also registers
  the newer bot-inline-send capture handler); it no longer assumes exactly one
  registered handler.
- Focused/regression suite (30 test files covering Appearance, video, insertion/
  inline/panel/callback ownership, History panel, Save engine + albums + album
  view-once + metadata + semantics, bandwidth governor/policy/egress/panel and
  database architecture doc), rerun after merging latest `origin/main`
  `50a4ae7`: **855 passed** (exit 0, 3 unrelated deprecation warnings).
- Upstream latest-main suite (`test_chat_interaction_modes.py`,
  `test_history_ai_tools.py`, `test_large_context_processing.py`,
  `test_model_maintenance.py`, `test_auto_delete_mode_and_interactions.py`)
  after the merge: **221 passed** (exit 0).
- A combined run that places `test_bandwidth_panel.py` before
  `test_chat_interaction_modes.py` shows 1074 passed plus 2 order-dependent
  failures in the Replace follow-up tests; the same 2 failures reproduce on
  unmodified `origin/main` `50a4ae7` and both pass when the suites are run
  separately, so they are pre-existing upstream test-order coupling rather than
  this change.
- `compileall -q backend tests`: passed (exit 0).
- `git diff --check`: passed (exit 0).

## 5. Remaining live Telegram/API verification gaps

- No live Telegram client/Helper Bot credentials were used here, so these are
  verified only by implementation and offline tests, not live delivery:
  - Helper Bot accepting `messages.UploadMediaRequest(peer=InputPeerEmpty(), …)`
    and the returned Helper `InputDocument` rendering as an inline video panel;
  - real `file_reference` expiry/rotation, video inline-result
    rendering/playback and keyboard/callback preservation in current Telegram
    clients;
  - live panel replacement transitions between text/image/video and caption
    limits across clients.
- No live Supabase/Render/bandwidth measurement was performed; limits and
  accounting behavior above are verified by the offline test suites and source
  review only.

---

# Implementation Report — Replace Inline Keyboard Preservation (2026-12-25 follow-up)

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS)

**Baseline:** `origin/main` `766a954` (forward commit, no history rewrite)

**Status:** implemented, tested and documented locally. No live Telegram
session was available, so the real button visibility after an edit was not
captured from the user's deployment.

## 1. Root cause (which edit removed the keyboard and why)

- After the first tool invocation, `backend/ai/tools/executor.py` calls
  `status_callback(label)`; in Replace mode this reaches
  `ReplaceRequestHandle.status()` in `backend/ai/chat_interaction.py`.
- `status()` called `_edit_inline_message(self.inline_edit_id, text, ...)`
  without keyboard rows. `_edit_inline_message` built
  `buttons=_built_buttons(raw_rows or []) or None`, so the first tool-progress
  edit sent `buttons=None`.
- Telethon's `edit_message(InputBotInlineMessageID, text=..., buttons=None)`
  calls `build_reply_markup(None)` and passes `reply_markup=None` to
  `EditInlineBotMessageRequest` (no markup flag). Telegram then removes the
  inline keyboard from the message. Live observation confirms the buttons were
  gone after this first tool-progress edit.
- The final/failure edit in `_deliver_texts` also passed no rows (the earlier
  keyboard commit had removed its `reply_answer_rows` variable), so it would
  have omitted the keyboard too. Callback views through `event.edit` already
  sent explicit buttons and kept their intentional keyboards.
- Proof with Telethon's own builder: `build_reply_markup(None)` returns `None`;
  `build_reply_markup(_built_buttons(reply_answer_rows(record)))` returns
  `ReplyInlineMarkup` with row sizes `[3, 2]`.

## 2. Fix

- `backend/ai/chat_interaction.py`: `_edit_inline_message` now requires explicit
  `rows`, builds the markup, and refuses an empty keyboard (logs
  `exc=EmptyInlineKeyboard`) instead of sending an edit without markup.
  `ReplaceRequestHandle.status()` sends `reply_answer_rows(current record)` on
  every tool-progress, search-result and summarization status edit.
  `_deliver_texts` sends `reply_answer_rows(record)` on final and failure edits.
  Direct callback edits send the view's own rows; event callback views and
  Dismiss behavior are unchanged. Same inline message ID, RTL layout, sources,
  ownership validation, single-message fitting and handoff are unchanged. No new
  message and no second execution path were added.
- `tests/test_chat_interaction_modes.py`: updated assertions to require the
  explicit 3+2 keyboard on every Replace inline edit and added two regression
  tests: (a) three consecutive tool-progress edits plus final delivery on the
  same inline message with keyboard checks and working Continue Search, Answer
  Is Wrong, answer, Sources, Chat mode and Dismiss callbacks; (b) a full
  `_execute_ai` Replace run with four consecutive tool-progress edits followed
  by a summarized long answer, verifying the same message ID and the explicit
  3+2 keyboard on all five edits.
- `AGENTS.md`, `INVESTIGATION.md`: updated Replace contract and evidence.

## 3. Tests

- Focused `tests/test_chat_interaction_modes.py`: **54 passed** in **3.42s**.
- Full suite `.venv/bin/python -m pytest -q --asyncio-mode=auto`: **8,746
  passed, 27 skipped** in **207.09s** (exit 0).
- `compileall -q backend tests` and `git diff --check`: exit 0.

## 4. Remaining live gaps

- No live Telegram verification: real visibility and clickability of the 3+2
  keyboard after repeated tool-progress edits, after summarization and on final
  delivery; real callback clicks and Dismiss after those edits. The code now
  sends explicit `reply_markup` on every edit, which matches the observed
  requirement.

---

# Implementation Report — Replace Mode Helper Inline Edit Identity (2026-12-25 follow-up)

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS)

**Baseline:** `origin/main` `238e289` (forward commit, no history rewrite)

**Status:** implemented, tested and documented locally. No live Telegram
session was available, so the live RPC error text was not captured from the
user's deployment; the next live failure logs Telegram's own RPC code/error.

## 1. Root cause and identity proof

- The Working Replace message is an inline result sent by the owner's account
  with the Helper Bot as `via_bot` (`messages.sendInlineBotResult` returns a
  user `Message`; Telethon 1.43 `types.Message` has no `inline_message_id`
  field).
- A via-bot inline message is edited by its inline bot through
  `messages.editInlineBotMessage` with the `InputBotInlineMessageID` Telegram
  issued. The owner's account cannot edit it through `messages.editMessage`
  with `(chat_id, message_id)`: Telegram's `messages.editMessage` error list
  includes `403 INLINE_BOT_REQUIRED` ("Only the inline bot can edit message"),
  mapped by Telethon to `InlineBotRequiredError`. The previous code called
  `self_client.edit_message(chat_id, message_id, text)`, so the final edit was
  refused; the failure-only fallback then sent a separate message and left the
  Working message untouched.
- The identifier is not derivable from chat/message ids: it contains the DC,
  owner and message access hash. Telegram supplies it in
  `updateBotInlineSend.msg_id` (present because the inline result has an inline
  keyboard) for the bot that owns the inline query, and in every inline
  callback query's `msg_id`. `updateBotInlineSend` requires Helper Bot inline
  feedback enabled via BotFather `/setinlinefeedback`.

## 2. Fix

- `backend/helper/inline_engine.py`: registers an `events.Raw(UpdateBotInlineSend)`
  handler on the Helper Bot; a waiter keyed by exact query
  (`ai_replace:<request_id>`) + owner is registered BEFORE the click; validates
  `user_id`, exact query and the presence of `msg_id`; packs/unpacks both
  `InputBotInlineMessageID` and `InputBotInlineMessageID64`; exposes the
  encoded message id.
- `backend/ai/chat_interaction.py`: captures the inline id after the inline
  send, checks its message id equals the sent message id, persists
  `inline_message_id` on the request record (with owner/chat/message already
  stored), and edits status/final/failure text and direct callback updates
  through `helper.edit_message(inline_id, text=..., buttons=...)` with explicit
  view rows for callback views (the keyboard-preservation follow-up below
  changed status/final from `buttons=None` to explicit reply_markup because
  Telegram removes the inline keyboard when an inline edit sends no markup).
  Callback queries also refresh/persist the exact inline id.
  The self-client edit path and the separate final-message fallback are
  removed. If the inline id is missing or mismatched, the Working inline result
  is deleted, the original is kept and Replace falls back to Edit; if the
  Helper inline edit still fails, the answer stays in the request registry and
  a Helper callback on the same message can still show it. RPC failures log the
  RPC error code/error; non-RPC exceptions keep type + sanitized trace only.
- `AGENTS.md`, `INVESTIGATION.md`: updated Replace contract and evidence.

## 3. Tests

- `tests/test_chat_interaction_modes.py`: **52 passed** (includes pack/unpack,
  updateBotInlineSend validation, raw-handler registration, missing/mismatched
  inline id fallback, callback persistence, legacy inline id, RPC failure
  logging/recovery, correct Helper client performs the edit, same message id,
  no extra sent message on success).
- Full suite `.venv/bin/python -m pytest -q --asyncio-mode=auto`: **8,744
  passed, 27 skipped** in **222.62s** (exit 0).
- `compileall -q backend tests` and `git diff --check`: exit 0.

## 4. Live gaps

- No live Telegram verification: real `updateBotInlineSend` delivery (requires
  `/setinlinefeedback`), Helper `editInlineBotMessage` accepting the captured
  id, keyboard preservation, callback edits and real provider summary timing.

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

# Follow-up Report — AI Replace Mode Presentation Fix (2026-12-25)

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS)

**Baseline:** `origin/main` `a133a75` (merged into this branch; prior base
`cc38d4c`). Unrelated remote work (`content_language.py`, AI settings,
`db/client.py`, supervisor startup restore, Helper peer resolution/logging)
was preserved unchanged. No history was rewritten.

**Status:** implemented, tested, and documented locally. No database/SQL,
Supabase change, Render configuration change, deployment, second executor,
second scheduler, Telegram client, or update loop was added.
`DATABASE_ARCHITECTURE.md` was not changed. Live Telegram behavior was not
verified here.

## 1. Root causes proven in source

- On the merged baseline, `ReplaceRequestHandle.deliver_success` called
  `render_replace_answer_chunks`, and `_deliver_texts` edited only `chunks[0]`
  into the inline Working message while sending every `chunks[1:]` through
  `_send_self_fallback` as NEW messages. Long search answers therefore posted
  the remaining result separately and left the Working inline message on the
  first part; if the in-place self edit failed, the fallback posted a separate
  message and left "Working..." untouched.
- Sources were not included in the final Replace message body; only the
  Sources subview listed them, and the main keyboard exposed source URLs
  directly. `reply_answer_rows` used `add_url` per source and `add_row` per
  control; both create a one-button row, so every button was full-width and
  stacked vertically.
- There was no single-message fitting/summarization path for oversized
  answers.

## 2. Changes

- **Single in-place message** (`backend/ai/chat_interaction.py`): kept the
  existing `ai_replace` inline builder and `inline_engine.trigger` flow. The
  initial inline result carries the final compact keyboard; the SAME inline
  message (same chat/message id) is edited for status and final text through
  the self client (`edit_message(chat_id, message_id, text)`, no buttons so
  Telegram preserves the Helper inline keyboard). `_deliver_texts` now edits
  exactly ONE final text and has no chunk loop or extra-message delivery.
- **Exact Replace layout + sources** (`backend/ai/tools/delivery.py`,
  `backend/ai/chat_interaction.py`): `render_answer_message(..., replace=True)`
  now renders the exact Replace quoted-question connector layout
  (`_replace_question_block` / `_replace_connector` / `_replace_answer_block`:
  ZWNJ+RLM isolation, directional `┘─`/`└─` elbow, `└`/`┘` marks, shared
  normalization and durable provenance) as ONE message. The final body appends
  a `Sources` block built from stored real `web_search`/`web_fetch` records.
  `format_replace_status` keeps the exact Working layout; standard Edit
  presentation is unchanged.
- **Long responses** (`backend/ai/chat_interaction.py`):
  `build_single_message_text` fits answer + source block within
  `delivery.SAFE_LIMIT` (4000 UTF-16 units). When too long it first asks the
  active provider (`engine.provider_manager.chat`) to summarize while
  preserving the main answer and findings, keeps the source block, and falls
  back to deterministic whole-line/sentence extractive summarization (first
  units = main answer, bullets prioritized, `…` marker). No blind truncation,
  no extra messages.
- **Compact keyboard** (`backend/ai/chat_interaction.py`): row 1 =
  `[Sources] [Continue Search] [Answer Is Wrong]`; row 2 =
  `[Chat mode] [Dismiss]`. Continue Search / Answer Is Wrong views also use a
  compact 3-button row. Main answer rows have no URL buttons; the paginated
  Sources view exposes the stored URLs.
- **Callbacks** (`backend/bot/handlers/ai_chat_mode.py`,
  `backend/ai/chat_interaction.py`): existing `ai_reply_*` callback behavior is
  preserved with owner, click-chat, request-id, exact final-message-id and
  closed-state validation; views edit the same message via the callback
  event's inline edit path. Direct fallback without an event edits Replace
  inline messages through the self client and Hybrid companion messages
  through the Helper Bot. Dismiss and failed-handoff cleanup use the owner
  principal matching the message (self client for inline Replace, Helper Bot
  for Hybrid).
- **Hybrid** (`backend/bot/handlers/ai_unified.py`,
  `backend/ai/chat_interaction.py`): companion uses the same compact keyboard;
  the actual delivered reply message id is stored as `answer_message_id`;
  `deliver_success` receives `engine=engine` for summarization. Hybrid answer
  delivery is unchanged.
- **Fallbacks preserved**: registration or inline Working send failure keeps
  the original and falls back to Edit; handoff persist failure deletes the
  Working inline message and keeps the original; only an in-place final edit
  failure uses the failure-only self-client fallback send, with the prompt
  kept in the registry.

## 3. Files changed (relative to `origin/main` `a133a75`)

- `backend/ai/tools/delivery.py`
- `backend/ai/chat_interaction.py`
- `backend/bot/handlers/ai_chat_mode.py`
- `backend/bot/handlers/ai_unified.py`
- `tests/test_chat_interaction_modes.py`
- `AGENTS.md`, `INVESTIGATION.md`, `IMPLEMENTATION_REPORT.md`
- `DATABASE_ARCHITECTURE.md` unchanged (no DB change)
- Merged remote files above are unchanged relative to `origin/main`

## 4. Tests and results

- `tests/test_chat_interaction_modes.py`: **43 passed**.
- Focused/regression batch (6 files): **192 passed**.
- Full suite `.venv/bin/python -m pytest -q --asyncio-mode=auto`: **8,735
  passed, 27 skipped** in **204.09s** (exit 0).
- `compileall` and `git diff --check`: verified after final edits.

Automated tests use fake/scripted self and Helper clients, the real inline
builder/renderer, in-memory `bot_settings`, and a fake provider manager. They
verify the final message id/edit path, keyboard row structure, long-response
summarization, callbacks, and regressions. They do not prove live Telegram
rendering or server-side edit/keyboard behavior.

## 5. Database changes

None. No new table/column/migration was added; request records still use the
existing `ai_chat_interaction_requests:v1` `bot_settings` document (additive
`answer_message_id` field only).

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

## Model Maintenance delivery — manual/automatic testing, refresh and provider updates

Implemented on `c278712` and merged forward with `origin/main` `6c74d00`
(2026-12-25); the merged large-context work from main is preserved untouched.

### Implemented behavior

- **Manual actions** in the new **Model Maintenance** panel (AI main panel,
  Provider panel and Test Modules results all link to it):
  - **Test Models** keeps the existing streaming Test Modules diagnostic.
  - **Refresh Models** runs the new multi-provider refresh and reports added,
    removed, returned and metadata-changed models.
  - **Update Providers** validates configured provider keys with isolated
    per-provider probes.
  - **Refresh Providers and Test Models** runs the combined workflow in order:
    Provider Update → Model Refresh → Model Testing → shared candidate pool.
- **Automatic schedules** for `provider_update`, `model_refresh`,
  `model_testing` and the optional `combined` workflow. Each job has its own
  toggle, schedule, Run Now, last/next execution and last result. Modes:
  every N minutes (1–1440), every N hours (1–168), daily HH:MM and weekly on
  multiple selected weekdays HH:MM, using the project's existing scheduling
  primitives and timezone convention (default `TZ`, fallback Asia/Tehran/UTC).
  Changes and disable take effect without restart; state is persisted in one
  bounded `bot_settings` document (`ai_model_maintenance:v1`) — no Supabase
  schema change. Schedules and results restore at boot through the existing
  `Supervisor` and are driven by the existing `TaskScheduler` wake loop (no
  second scheduler/executor/loop).
- **Overlap, duplicate and catch-up safety**: one in-memory single-flight claim
  covers manual Test Modules streaming, manual maintenance actions, scheduled
  jobs and recovery. Due boundaries advance before execution; an occurrence
  more than 60 seconds overdue is skipped forward (`missed_during_downtime`),
  never replayed. When the combined schedule is due, overlapping individual
  due jobs are consumed by the combined run instead of duplicated.
- **Provider recovery**: temporary rate limits, exhausted quota, authentication
  failures, removed/invalid models and temporary errors stay distinct.
  Cooldowns and `Retry-After` are respected; eligible due recovery is driven by
  the same scheduler. Recovery rechecks only the affected provider, refreshes
  its catalog when possible, retests eligible models and restores proven
  models to the existing ProviderManager candidate pool and health state.
  User-disabled providers are never probed, enabled or modified; credentials
  and endpoints are never overwritten or invented; auth failures are not
  auto-retried (a manual recheck or changed credential can recover them).
- **Last-known-good preservation**: a failed or incomplete model discovery
  keeps the previous catalog and removes nothing; only a complete successful
  response updates the current catalog. `ever_seen` distinguishes new models
  from previously unavailable models that returned. Only complete test runs
  publish the pool; partial runs never replace saved results or the pool.
- **Resource protection**: bounded provider refresh/probe concurrency (3),
  one-at-a-time testing per provider, reuse of refreshed catalogs by Model
  Testing/combined runs to avoid duplicate discovery, isolated per-provider
  failures, concise credential-free logs, and bounded persisted state.
- **UI**: manual vs automatic actions are separated; panels show schedule
  status/configuration, last and next execution, provider discovery results,
  discovered/tested/passed/failed/skipped counts, cooldown waits, partial
  failures and recovery status. Existing Test Modules, Provider, Model
  Fallback and Automatic Fallback panels/callbacks remain registered.

### Changed files

| File | Change |
|---|---|
| `backend/ai/model_maintenance.py` | New persisted maintenance service: schedule validation/modes, single-flight claims, provider gating/blocks, catalog change detection/LKG, testing analysis/pool/health/snapshot recording, combined workflow, due scheduling/recovery, formatting helpers. |
| `backend/ai/model_discovery.py` | Records last discovery HTTP status and `Retry-After` (delta or HTTP date), exposes `get_last_fetch_error`; clears error metadata on resets/cache clears. |
| `backend/ai/discovery.py` | Added ENV-only `scan_provider_configs()` and isolated `probe_provider(name)` without cache writes. |
| `backend/ai/model_tester.py` | Optional maintenance inputs (`providers_status`, `catalogs`, `skip_providers`, `skip_pairs`, `preserve_providers`, `per_provider_concurrency`) with backward-compatible call signatures and per-provider semaphores. |
| `backend/ai/providers/manager/manager.py` | Added `get_model_candidates`, `provider_health_state`, `record_maintenance_success`, `record_maintenance_failure` (auth/quota/rate/removed/temporary classification). |
| `backend/ai/task_scheduler.py` | Optional maintenance hook on the existing wake loop; launches one tracked execution task and cancels it on stop; next-due hint included in sleep calculation. |
| `backend/runtime/supervisor.py` | Loads persisted maintenance state at boot (non-fatal timeout-guarded) and passes the service to `TaskScheduler`. |
| `backend/bot/handlers/ai.py` | Model Maintenance + automatic job panels, manual/automatic callbacks and inputs, links from AI/Provider/Test Modules panels, single-flight coordination for streaming tests. |
| `backend/bot/handlers/ai_test_progress.py` | Releases the model_testing claim and records the completed streaming payload into maintenance state (without a second snapshot write). |
| `tests/test_model_maintenance.py` | New regression suite covering all required manual/automatic, scheduling, persistence, overlap, ordering, isolation, recovery, catalog change, runtime pool, UI and backward-compatibility scenarios. |
| `IMPLEMENTATION_REPORT.md`, `ROADMAP.md` | Delivery record and roadmap status. |

### Validation

- Focused post-merge suite (`tests/test_model_maintenance.py`, model tester/candidate/fallback/editor suites, task scheduler, runtime wiring, Glass UI, model selection, large-context processing and chat interaction modes): **339 passed**.
- Full suite after merging `origin/main` (`PYTHONPATH=/tmp/pydeps:. python3 -m pytest -q`): **8,847 passed, 27 skipped, 1 failed**; the single failure is `tests/test_40_usage_read_side.py::test_daily_usage_read`, an unrelated existing time-of-day boundary test (26-hours-ago sample crosses two UTC dates near midnight); it reproduces alone and was not modified in this delivery.
- `python3 -m compileall -q backend tests`: exit 0.
- `python3 -m py_compile` all changed files: exit 0.
- `git diff --check`: exit 0.

### Remaining verification gaps

- No live Telegram session, live provider/network calls or deployment were run;
  tests use scripted discovery/providers and an in-memory settings store.
- Large-context distribution, chunk scheduling and synthesis logic were not
  modified.

---

## 7. Continue Search / Answer Is Wrong callback fix (2026-12-25)

### Confirmed root causes

1. **Actual callback payload parse rejected both buttons before any work.**
   `reply_answer_rows` emits `action:ai_reply_continue:<rid>` and
   `action:ai_reply_wrong:<rid>` with no trailing colon. The existing callback
   router splits `action:` once, so `_ai_reply_continue_action` and
   `_ai_reply_wrong_action` receive `extra="<rid>"` and call
   `_parse_request_extra(extra, with_value=True)`, which requires a
   `request_id:value` split. It returned `(None, "")`, so both handlers returned
   early with no request lookup, no status edit, no AI execution and no final
   edit. Existing tests passed `f"{rid}:"` (a trailing colon not present in the
   live keyboard), which masked the defect. The same parsing mismatch affected
   `ai_reply_close` (Dismiss).
2. **The AI execution stage was absent even after parsing.** The current
   `continue_reply_search` only rendered `reply_continue_view` ("Send the next
   search request as a new message"), and `mark_reply_wrong` only rendered
   `reply_wrong_view` ("Send a new message with the correction"). Neither
   resolved the engine, built a follow-up request, called
   `engine.execute`/Dispatcher/ToolRegistry/ToolExecutor, or produced a new
   answer for the inline message.

### Implemented fix

- `backend/bot/handlers/ai_chat_mode.py`: one-argument actions (`continue`,
  `wrong`, `close`) parse the request id from the actual payload form (with or
  without a trailing value separator). Continue Search and Answer Is Wrong
  obtain the existing engine through `ai_unified._get_engine()` and schedule the
  bounded follow-up; the callback router still acknowledges the click before
  dispatch.
- `backend/ai/chat_interaction.py`: removed the prompt-only Continue/Wrong
  views. Both buttons now run `_execute_reply_followup` through the existing
  `engine.execute` call (same Dispatcher, ToolRegistry, ToolExecutor, persisted
  config restore and AI concurrency limiter), in a guarded background task so
  the callback returns promptly and the panel turn is released. The request
  prompt includes the original question, the previous answer and stored source
  records. Progress edits and the final answer use the same inline message
  identity (`editInlineBotMessage` for Replace, Helper edit or callback event for
  Hybrid) and always carry `reply_answer_rows` (compact 3+2 keyboard). Final
  text uses `build_single_message_text(..., replace=True)` to keep RTL layout,
  source references and one-message fitting; sources merge old and new records.
  Engine/result/edit/persist failures restore or mark the previous answer with
  safe stage logs (`followup_*`, request/action ids, exception type and sanitized
  trace only). Duplicate clicks while a request is in flight are ignored and
  logged; expired/closed/missing requests show a safe notice with the keyboard
  intact and never run AI.
- `tests/test_chat_interaction_modes.py`: updated callback expectations and
  added real-payload regressions through `register_callback_handlers`: Continue
  Search and Answer Is Wrong each acknowledge before engine work, run the
  intended AI request with original question/previous answer/sources, edit the
  same inline message with progress and final text and a 3+2 keyboard, keep
  sources and no new messages; duplicate click, closed request, missing request
  and exception/failure restoration are covered with safe log assertions.

### Validation

- Focused `tests/test_chat_interaction_modes.py`: **60 passed**.
- Focused callback/save regression batch (`test_chat_interaction_modes.py`,
  `test_callback_latency_burst.py`, `test_save_reply_panel_edit.py`): **111
  passed**.
- Full suite (`python3 -m pytest -q` with the three pre-existing untracked
  files excluded: `tests/test_runtime_session_terminal.py` fails collection on
  the missing `backend.bot.client.TERMINAL_SESSION_MESSAGE`;
  `tests/test_provider_failure_classification.py` and
  `tests/test_settings_persistence_regressions.py` are old-branch artifacts
  that fail on this main baseline; all three were left untouched): **8,752
  passed, 27 skipped, 3 warnings** in **190.33s**.
- `python3 -m compileall -q backend tests` and `git diff --check`: exit 0.
- Live Telegram verification (real Helper callback click, inline edit delivery
  and production provider/tool execution) was not possible in this environment.

## 8. Source presentation by AI interaction mode (2026-12-25)

### Inspected current rendering

- Replace built `_source_block` as `Sources` + numbered `title — raw URL` lines plus
  `+N more in Sources`, then appended it inside `build_single_message_text`
  before the Replace answer layout. The source records were also stored on the
  request record for the Sources button and follow-ups.
- Default Edit called `deliver_response` with the normalized answer text only;
  it had no separate source-list presentation and no Sources button.
- Hybrid delivered the normal answer as a new reply and used the Helper
  companion's Sources button/view for stored records.

### Implemented behavior

- **Replace**: `build_single_message_text` now renders the answer only. No
  `Sources` heading, raw source URLs or `more in Sources` note enter the body.
  All source records remain in the request registry, so the Sources button,
  Continue Search and Answer Is Wrong still see every real web record. Replace
  inline edits pass `link_preview=False` (`no_webpage=True` through Telethon),
  and the Replace callback/follow-up event fallback also disables previews. The
  same inline message, Replace RTL connector layout and explicit 3+2 keyboard
  stay unchanged.
- **Default Edit**: `ai_unified._execute_ai` extracts real source records with
  the existing `chat_interaction.extract_sources(result)` and passes them to the
  existing `deliver_response` path. Delivery appends a compact `Sources` list
  using short source titles (or the hostname when the title is empty/url-like),
  capped at 48 UTF-16 units, with each label wrapped in a Telegram
  `MessageEntityTextUrl` link. Raw long URLs are not displayed, link previews
  are disabled, and the answer's normalization, provenance, RTL layout and
  existing chunking are preserved. The compact block follows the last answer
  message; if a near-limit answer cannot hold it, it is sent as one additional
  compact message rather than truncating the answer. The compact section is
  separated from the answer by a visible horizontal line (`─────────`); with no
  stored source records neither the separator nor the section is added. Link
  offsets are computed in UTF-16 against the final rendered text, so Persian
  text, bidi isolation, emoji surrogate pairs and provenance-marker insertion
  stay exact.
- **Hybrid**: unchanged. Its normal reply remains plain as before, and stored
  sources remain available through the Helper companion Sources button.

### Regression coverage and validation

- `tests/test_chat_interaction_modes.py` now verifies: Replace bodies omit
  source headings/URLs/notes while records remain for Sources and follow-ups;
  Replace edits suppress previews and keep the 3+2 keyboard; default Edit shows
  compact text links with exact UTF-16 entity offsets under Persian RTL layout
  and emoji, no raw URLs and no previews; long Edit answers preserve all answer
  chunks and show the compact source block within `SAFE_LIMIT`; and Hybrid's
  normal reply behavior is unchanged.
- Focused source/presentation/callback batch (`test_chat_interaction_modes.py`,
  `test_ai_presentation_redesign.py`, `test_67_ai_output_pipeline.py`,
  `test_media_scope_and_delivery.py`, `test_ai_provenance.py`,
  `test_history_ai_tools.py`, `test_callback_latency_burst.py`,
  `test_save_reply_panel_edit.py`): **395 passed**.
- Full tracked suite (`python3 -m pytest -q` excluding the three pre-existing
  untracked old-branch files noted in section 7): **8,755 passed, 27 skipped,
  3 warnings** in **171.49s**.
- `python3 -m compileall -q backend tests` and `git diff --check`: exit 0.
- Live Telegram verification of actual text-link rendering and preview
  suppression was not possible here; tests use fake Telethon events and assert
  the emitted `formatting_entities`, UTF-16 offsets and `link_preview=False`.

## 9. Remove duplicate model-generated source sections (2026-12-25)

### Root cause

- The model sometimes included its own trailing source list in the answer text
  (`Sources`, `منابع`, `منابع برای جزئیات بیشتر`). The delivery renderer only
  controlled the source block it appended itself, so Default/Edit rendered the
  model's raw list and then appended the compact stored-source block, and
  Replace rendered the model's list in the answer body because only the old
  renderer source block had been removed.

### Implemented behavior

- **Shared stripping**: `delivery.strip_source_sections` removes only a
  trailing section under a recognized source heading, including markdown
  headings/list markers and `+N more in Sources` lines. Inline URLs, citations
  and answer prose are preserved.
- **Default / Edit**: `deliver_response` strips a trailing model-generated
  source section before normalization. With stored source records it appends
  one compact `Sources` section separated by a visible horizontal line
  (`─────────`) with short clickable `MessageEntityTextUrl` labels and link
  previews disabled. With no stored records it adds neither separator nor
  section.
- **Replace**: `build_single_message_text` strips the model-generated source
  section for initial answers and both follow-ups (Continue Search and Answer
  Is Wrong), so no source section/list or “more in Sources” text enters the
  body. Stored source records stay intact for the Sources button, and the same
  inline message and 3+2 keyboard are preserved.
- **Hybrid**: unchanged.

### Tests and validation

- Added regressions in `tests/test_chat_interaction_modes.py` for model
  generated Persian and English source sections, inline answer URL/citation
  preservation, Default/Edit compact section with separator and UTF-16 link
  offsets, no-source omission, Replace initial answer and both follow-up
  actions, same-message/3+2 keyboard retention, and Sources button retrieval.
- Focused `tests/test_chat_interaction_modes.py` +
  `tests/test_ai_presentation_redesign.py`: **141 passed**.
- Full tracked suite (`python3 -m pytest -q` excluding the three pre-existing
  untracked old-branch files noted in section 7): **8,761 passed, 27 skipped,
  3 warnings** in **182.18s**.
- `python3 -m compileall -q` on the changed Python files and
  `git diff --check`: exit 0.
- Live Telegram verification (real rendered separator, text-link entities,
  preview suppression and model output) was not possible here; fake events
  validate emitted text, entities/offsets and `link_preview` flags only.

## 10. Inline source paragraph and malformed link stripping (2026-12-25)

### Root cause

- `delivery.strip_source_sections` only matched standalone source heading
  lines whose whole text was `Sources`, `منابع` or `منابع برای جزئیات بیشتر`.
  The model can append a trailing
  `منبع: [title](url)، [title](url` paragraph instead: singular `منبع`, a
  colon, and inline Markdown links on the same line. That line was never
  recognized, so it stayed before the renderer's compact Sources block in
  Default/Edit and stayed in the Replace body (initial answers and
  Continue Search / Answer Is Wrong follow-ups).

### Implemented behavior

- `strip_source_sections` now recognizes standalone headings and inline source
  paragraphs in English and Persian (singular/plural forms `منبع`, `منابع`,
  `منابع برای جزئیات بیشتر`, optional ZWNJ/plural `ها`, bold/markdown or list
  decoration, and optional colon). Inline paragraphs require link evidence and
  are removed only as a trailing region whose remaining tail lines are source
  entries. Valid and malformed Markdown links (`](` with a missing closing
  parenthesis) are accepted by the source-line detector.
- Answer prose, meaningful inline URLs and citations (for example
  `منبع [1]` or `منبع: [1]`) are preserved. Default/Edit still appends exactly
  one separator and one compact stored-source Sources block with UTF-16
  text-link entities; Replace still appends nothing and keeps stored records
  for the existing Sources button.

### Tests and validation

- Added regressions in `tests/test_chat_interaction_modes.py` for the exact
  observed malformed inline `منبع:` source paragraph, singular/plural English
  and Persian forms, preservation of inline citations, Default/Edit compact
  block and UTF-16 entities, Replace initial answer and both follow-up actions,
  stored source retrieval through the Sources view, and unchanged 3+2 keyboard.
- Focused `tests/test_chat_interaction_modes.py`: **72 passed**.
- Focused delivery/provenance batch (`test_ai_presentation_redesign.py`,
  `test_67_ai_output_pipeline.py`, `test_ai_provenance.py`,
  `test_media_scope_and_delivery.py`): **216 passed**.
- Full suite `python3 -m pytest -q`: **8,764 passed, 27 skipped, 3 warnings**
  in **193.71s**.
- `python3 -m compileall -q` on the changed Python files and
  `git diff --check`: exit 0.
- Live Telegram verification of the rendered separator, text-link entities,
  malformed-link stripping and preview suppression was not possible here; fake
  events validate emitted text, entities/offsets and `link_preview` flags only.


## 11. Automatic auto-delete mode selection and shared response interactions (2026-12-25)

### Root causes and integration points

- Interaction modes had three values (Edit/Standard, Replace, Hybrid) with a
  manual global default plus per-chat overrides. Hybrid kept the original
  request and sent a new reply, so only Hybrid and Replace had the shared
  interaction keyboard; normal AI chat and most AI tools did not.
- Delivery mode is now resolved per chat from the real Telegram auto-delete
  timer (`messages.getPeerDialogs` → `Dialog.ttl_period`) in
  `backend/telegram_api/auto_delete.py` and `backend/ai/chat_modes.py`.
- `backend/ai/chat_interaction.py` holds the shared capability-filtered
  keyboard, views, callbacks and follow-up execution for both modes.
- `backend/bot/handlers/ai_unified.py` snapshots the timer-selected mode once
  per request, keeps Replace on the existing Helper inline query/menu flow,
  and attaches the shared interaction companion to Default/Edit answers.
- `backend/bot/handlers/ai_chat_mode.py` and `backend/bot/handlers/ai.py`
  expose only the automatic rule/current timer state; manual mode controls and
  obsolete mode actions were removed. `RuntimeSupervisor._restore_ai_chat_modes`
  still loads the legacy document safely at boot.

### Implemented behavior

- Modes: **Default/Edit** (`edit`) and **Replace** (`replace`) only. Any
  active auto-delete timer (any positive duration, no threshold) selects
  Default/Edit; a disabled timer (None/0) selects Replace; unknown state or a
  detection/Telegram failure selects Default/Edit. Timer lookup is cached per
  chat (60s known, 10s unknown) with per-chat single-flight locking and a 5s
  RPC timeout; failures never break an AI request.
- Legacy `ai_chat_interaction_mode:v1` data is read-only and tolerant:
  obsolete `hybrid` defaults/overrides are ignored safely, legacy request
  records with `hybrid` normalize to `edit`, and no migration or document
  rewrite occurs. Unrelated settings and stores are untouched.
- Replace keeps the Helper inline query/menu flow, ownership rules, exact
  chat/message binding, RTL connector layout, compact keyboard, Sources,
  Continue Search, Answer Is Wrong, Chat mode and Dismiss. Callback views and
  follow-ups edit the same Helper inline message; Dismiss deletes it with the
  self client.
- Default/Edit keeps in-place edits plus the compact clickable Sources block
  and separator (duplicate trailing model source lists stripped). Its shared
  controls live on a Helper companion (`attach_edit_interaction`); companion
  failure never affects the answer. Follow-ups edit the owner's answer via the
  self client; Dismiss deletes only the Helper companion.
- Shared capabilities: Sources only when real normalized web sources exist;
  Continue Search only for web/search-backed results or stored sources;
  Answer Is Wrong only when no tools ran or only read-only retry-safe tools ran
  (mutating, confirmation-required and unknown tools hide it); Chat mode and
  Dismiss when the interaction message exists and ownership allows. Replace
  keeps an optimistic compact 3+2 placeholder while working and filters the
  final keyboard by real capabilities. Unsupported/forged follow-up actions are
  rejected without running AI.
- Normal AI chat, AI search and all applicable AI tools use the same shared
  interaction/delivery/callback path through the existing engine, Dispatcher,
  ToolRegistry, ToolExecutor and RuntimeSupervisor; no second executor,
  scheduler, client or update loop was added.

### Tests and validation

- Added `tests/test_auto_delete_mode_and_interactions.py` (20 tests): timer
  classification for seconds/minutes/hours/days/weeks/longer durations and
  invalid values; `GetPeerDialogs` lookup/caching/single-flight/failure;
  automatic selection and failure-safe fallback; no repeated RPC across AI
  requests; timer-disabled Replace inline flow; timer-active Default/Edit
  companion delivery; obsolete saved values and unrelated settings preserved;
  capability matrix across normal chat, AI search, read-only, mutating,
  confirmation-required and unknown tools; Replace button filtering; edit
  companion callback binding/authorization; automatic read-only mode view;
  follow-up answer edits with compact sources/entities; capability-denied
  follow-ups; duplicate follow-up single execution; Dismiss ownership; and no
  duplicate delivery.
- Updated `tests/test_chat_interaction_modes.py` for automatic modes,
  Default/Edit companion behavior, capability-filtered keyboards, removed
  manual mode actions and legacy compatibility; **92 passed** across the two
  focused files.
- Full suite result is recorded in the final delivery report.
- Live Telegram verification (real timer RPC, inline feedback, rendered
  text-link entities and RTL layout) was not possible in this environment;
  fake Telegram clients/events validate requests, emitted text, entities and
  ownership flags only.

## 12. Exceptional large-context processing (2026-12-25)

### Evidence, proven root causes and remaining unknowns

- The observed production request (~202s, four `summarize_history` calls, two
  successes/two failures, delivery marked successful with no visible answer)
  was traced through the existing dispatcher/tool loop. Four calls match the
  dispatcher's bounded tool rounds: up to `MAX_TOOL_ROUNDS = 3` continuation
  rounds plus one round-limit salvage execution. Repeated model-emitted
  `summarize_history` calls were therefore the source of the repeat work, not
  provider retries or separate processing stages owned by the history service.
- Proven code causes within the missing-response scope: (1) the dispatcher did
  not deduplicate identical history-processing calls or cap history calls per
  request, so a model could re-request the same history after a completed
  summary; (2) when a continuation provider round failed after an authoritative
  read tool (`summarize_history`/`translate_history`/other verbatim reads) had
  already produced its result, the dispatcher substituted the completed result
  text but kept `success=False`, so the normal successful-response delivery
  path did not deliver the completed summary as the answer.
- Fixed: dispatcher deduplicates completed history calls by `(tool, canonical
  args)`, caps history-tool executions per request at 2 (including salvage),
  suppresses duplicate/capped pending calls, preserves the completed summary
  verbatim when a continuation fails, and marks that preserved result as a
  success so it reaches the original chat/message delivery path.
- Unknown without live logs: which exact provider failure categories occurred
  in the two failed calls, and whether delivery was marked successful because
  of a status-message edit/accepted request versus confirmed final-message
  delivery. The new tracing separates `provider_success`, `delivery_confirmed`
  and `delivery_outcome` so future live evidence can distinguish these.

### Implementation

- `backend/ai/providers/manager/manager.py`: added read-only
  `context_model_eligible(...)` and `context_model_pool(...)`. The pool uses
  only the active primary (when it passed Model Testing) and the persisted
  Model Testing AVAILABLE candidate pool (`_model_candidates`), excluding
  untested provider defaults/legacy lists. Existing health, enablement, model
  cooldown/quarantine/unavailable, capability and measured provider-latency
  rules are reused; no provider call or routing-policy change is made.
- `backend/services/history_ai_service.py`: added automatic large-context
  activation only when the assembled history exceeds the primary model's safe
  input budget (context limit minus instruction/output reserves and a 15%
  safety factor; unknown metadata uses a conservative 8192-token context) or
  the existing path's capacity is exceeded and parallel chunking is needed.
  Normal requests keep the existing single-model path unchanged. Large
  histories are split on message boundaries, preserving chronology, message
  ids and available reply relationships. Each chunk is pinned to ONE eligible
  model through existing `ProviderManager.chat` manual routing with
  `fallback=False`; work is distributed round-robin by capacity/measured
  latency with at most 4 models, global concurrency 4 and per-model concurrency
  1. Only failed chunks retry, on another eligible model, up to 3 attempts and
  never re-running completed chunks. Summaries are merged by one eligible model,
  with hierarchical batching/splitting when intermediate summaries exceed the
  model budget. Failures return an honest error and never a partial result.
  Translation uses the same bounded engine; no second executor/scheduler/
  provider stack is added.
- `backend/ai/latency.py`: allow-listed large-context trace metadata keys
  (activation reason/estimated input, chunk count/budget/model assignment/
  concurrency, retries/failures/completed/failed, synthesis duration/levels/
  hierarchical, total latency, provider success vs delivery outcome) and a
  bounded machine-token length for `model_assignment`.
- `backend/bot/handlers/ai_unified.py`: sets `provider_success`,
  `delivery_confirmed` and `delivery_outcome` on success/skip/failure/empty/
  timeout/cancel/error paths; delivery spans carry their own success flag.
- `backend/ai/engine/dispatcher.py`: history-call dedup/cap, salvage guard,
  completed-summary preservation and success flag on continuation failure;
  final fallback prefers the completed history result over a later failure.
- Structured logs `AI_LARGE_CONTEXT_ACTIVATED`, `AI_LARGE_CONTEXT_CALL` and
  `AI_LARGE_CONTEXT_TRACE` carry only bounded machine tokens/counts/model ids —
  never message bodies, prompts or credentials.

### Tests and results

- Added `tests/test_large_context_processing.py` (18 tests): normal request
  unchanged, missing-metadata conservative budget, oversized activation and
  bounded distribution, no broadcast, untested model exclusion, reply
  relationship preservation, failed-chunk-only retry, cooling/disabled/
  unavailable model exclusion, exhausted fallback with no partial summary,
  single eligible model, large translation id preservation, hierarchical
  intermediate synthesis, controlled-delay parallel vs simulated sequential
  sum, latency/log privacy, repeated history-call dedup, execution cap,
  continuation-failure summary preservation, provider-vs-delivery distinction,
  and concurrent chat/request isolation.
- Ran focused existing regression suites together with the new file:
  `tests/test_history_ai_tools.py`, `tests/test_language_contract.py`,
  `tests/test_ai_latency_instrumentation.py`, `tests/test_history_capacity.py`,
  `tests/test_automatic_fallback_contract.py`,
  `tests/test_automatic_model_fallback.py`,
  `tests/test_task_routing_reliability.py`, `tests/test_chat_interaction_modes.py`,
  `tests/test_tool_calling_root_cause_fixes.py`,
  `tests/test_ai_tool_decision_policy.py`, `tests/test_semantic_intent_boundary.py`:
  **315 passed**. `python3 -m compileall -q backend` and `git diff --check`
  passed.
- The parallel-vs-sequential comparison is a controlled scripted-provider delay
  test only; no production speedup is claimed without live measurements.

### Remaining live verification gaps

- No live Telegram account, real provider calls, or live Model Testing run was
  available here; provider failure details, real latency improvement, Telegram
  delivery confirmation and real cooldown behavior need production/live logs.
- Existing retry/fallback behavior for normal requests is preserved by tests,
  but live interaction between the new bounded large-context path and the
  production provider quota/cooldown state remains unverified.

## 13. Dynamic multi-model large-context scheduling (2026-12-25)

### Evidence and proven root causes (production request `233b79b9abb0`)

- **Static chunk reservation + up-front tasks.** In the previous implementation
  (`e63a339`), `_execute_large_batches` assigned each chunk to one model up front
  and created all tasks/semaphores immediately. A slow or failing model kept its
  reserved chunks; a fast/idle model could not take them. With 11 chunks and
  concurrency 4, three chunks remained stuck for about 60.5s, the batch failed,
  and final synthesis never ran because it waited for all chunks to succeed.
- **Collapsed provider errors.** `_call` raised a generic `HistoryAIError` for
  all provider failures, so the scheduler could not distinguish input-length
  400, 429, model 404, auth, timeout or empty output. It had no context-length
  splitting, no request-scoped 404 exclusion, no cooldown recovery waiting and
  no category-specific reassignment.
- **No per-provider concurrency bound.** The large-context scheduler bounded
  global/model concurrency but not providers. ProviderManager's provider
  semaphore defaults (4, zai 2) allowed different models of the same provider to
  run concurrently and consume the same provider quota.
- **Eligibility mismatch for the configured primary.** Production Model Testing
  published `proven_usable_candidates(..., include_configured=False)` into
  `_model_candidates`, which excludes the configured default model, while
  `context_model_pool` required the primary to be in the tested set. The active
  primary could therefore be missing in production even when Model Testing
  marked it AVAILABLE; tests masked this by putting the primary directly into
  `_model_candidates`.
- **`shared_enabled=false` semantics (proven from source).** In
  `ProviderManager.chat`, `shared_enabled` is only a log label for ONE routing
  call: it is true only when the caller sets `routing.fallback=true` and the
  global Automatic Fallback toggle is on. Large-context chunks deliberately pin
  `routing={mode: manual, provider, model, fallback: false}` so each call is
  one fixed model; multi-model work was selected earlier by
  `history_ai_service`. Thus the per-call `shared_enabled=false` log did not
  mean the whole request used one model. The scheduler now keeps pinned calls,
  and also honours the global fallback switch: disabled means primary-only and
  no silent multi-model override.

### Implementation

- `backend/ai/providers/manager/manager.py`, `health.py`:
  `ProviderHealthState`/health adds `concurrency_limit(name)`, reused by
  `acquire`; manager adds `replace_tested_models`, `provider_concurrency_limit`
  and `context_model_wait_seconds`. `context_model_pool` now uses the complete
  Model Testing AVAILABLE evidence (`_tested_available`, including the
  configured primary) unioned with `_model_candidates`, includes the primary
  only when tested, and returns `fallback_enabled`. When global fallback is
  disabled the pool is primary-only. Existing health, enablement, cooldown,
  quarantine, unavailable and capability rules are reused.
- `backend/ai/model_tester.py`, `candidate_pool.py`: Model Testing computes the
  complete AVAILABLE list (with configured model) and publishes it as optional
  `tested_available` evidence; candidate pool load/restore repopulates
  `_tested_available`. Old publish/load/restore contracts remain compatible.
- `backend/services/history_ai_service.py`:
  - Strict eligibility: every dispatch rechecks
    `manager.context_model_eligible`/waits against Model Testing evidence; no
    untested/disabled/cooling/unavailable model receives chunk or synthesis
    work. When large context is needed and no eligible model exists, the
    request fails explicitly instead of using an untested default.
  - Dynamic shared queue: one pending deque/list of `_WorkItem`s with attempts,
    tried-model pairs, split depth and chronological order. A work-conserving
    scheduler dispatches to any eligible model with free global/provider/model
    capacity, prefers least-assigned compatible models, and immediately gives
    the next compatible pending item to whichever model finishes first. Per-
    provider concurrency is capped at `min(LARGE_CONTEXT_PER_PROVIDER_CONCURRENCY,
    manager.provider_concurrency_limit(provider))` (1 by default), per-model 1,
    global min(4, model count). Completed items are kept; only failed items are
    requeued. No duplicate in-flight item is dispatched; completion is stored
    by original order and sorted before synthesis.
  - Error-specific recovery: `_classify_provider_failure` normalizes
    metadata/provider_matrix/text into `rate_limit`, `model_not_found`,
    `context_length`, `auth`, `timeout`, `transient`, `empty`,
    `invalid_output`, `invalid_request`, `deadline`, `provider`. 404 excludes
    the model for the request and requeues the chunk; auth excludes the
    provider; 429 applies existing ProviderManager cooldown and work continues
    on other providers (bounded same-model cooldown retry only when no other
    option and the wait fits the remaining deadline/wait cap); timeout/transient
    and empty/invalid output have bounded retries/reassignment; context-length
    errors reduce that model's learned budget and use a compatible model or
    bounded ordered splitting. Explicit per-item attempt cap (3), total call
    bound, split depth 3, split-event cap 32, recovery wait cap 10s and the
    request deadline prevent loops/storms. Cancellation/deadline/terminal
    failure cancels and awaits all in-flight child tasks.
  - Adaptive splitting: each model has a safe input budget from verified context
    metadata (system/metadata/output reserves + 15% margin; conservative 8192
    fallback when unknown). Chunks only go to models whose budget fits. On a
    confirmed context-length error the failed item is requeued to a compatible
    model if usable, otherwise split into ordered subchunks; a single oversized
    `[id] text` line (including reply suffix) is split without dropping text or
    id, translation parts for the same id are merged chronologically.
  - Synthesis/translation: final synthesis starts only after all required chunks
    have valid results and receives them in original chronological order;
    oversized synthesis payloads use bounded hierarchical merge batches with the
    same eligibility/queue/recovery rules. Successful chunks are never rerun
    during synthesis. Translation uses the same queue and preserves message ids,
    chronology and reply metadata. Incomplete work fails honestly (no partial
    summary presented as complete).
  - Observability: structured `AI_LARGE_CONTEXT_ACTIVATED`, `_CALL`, `_SPLIT`,
    `_REQUEUE` and `_TRACE` logs plus latency metadata add chunk totals/pending/
    in-flight/completed/failed/split, total attempts, per-call provider/model/
    duration/attempt/split depth, reassignment/retry reasons, provider limits,
    synthesis status/timing/levels/hierarchical and total elapsed. Messages,
    prompts and credentials are not logged; only bounded machine tokens/counts.
- `backend/ai/latency.py`: allow-list extends the new bounded diagnostic keys.
  Existing dispatcher history-tool dedup/cap and provider_success vs
  delivery_confirmed/delivery_outcome separation are preserved.

### Tests and results

- `tests/test_large_context_processing.py` now has **34 tests** (18 existing +
  16 new deterministic mocked-provider tests). New coverage pins: only tested
  AVAILABLE models receive requests (including untested configured primary),
  fast model takes pending chunks, slow model does not block others, same-
  provider models respect provider concurrency, 429 cooldown keeps work on
  another provider, 404 exclusion + requeue, context-length bounded splitting and
  recovery, oversized single-message split preserving id/reply/content, no
  reprocessing of successful chunks, out-of-order completion chronological
  synthesis, all-providers-unavailable bounded termination, fallback-disabled
  primary-only and shared_enabled=false semantics plus enabled multi-model
  routing, large synthesis without duplicate tool calls, delivery failure not
  confirmed, cancellation/deadline child-task cleanup, and the ~52k-token
  11-chunk mixed 429/404/context-length regression that recovers in order.
  Existing 18 tests continue to pass.
- `tests/test_history_ai_tools.py` helper now supplies one Model Testing
  candidate to match the strict-eligibility contract; that suite (65 tests)
  plus the large-context file: **99 passed**.
- Focused regression run across candidate pool, Model Testing results/snapshot,
  automatic fallback contract/model, task routing/fallback suites, history AI
  tools, latency instrumentation and provider fallback traffic (14 test files):
  **290 passed** (with `python3 -m compileall -q backend tests` and
  `git diff --check` passing).
- `python3 -m compileall -q backend tests`, `git diff --check` passed.
- No production speed improvement or live Telegram delivery is claimed: tests
  use mocked providers and controlled delays only.

### Remaining verification gaps

- No live Telegram/provider/Model Testing verification was available; real
  provider failure categories, actual cooldown/quota timing, production latency
  change and confirmed Telegram final-message delivery remain unverified.
- `tests/test_model_tester.py` could not be collected here because the offline
  environment lacks `fastapi`; other Model Testing result/snapshot tests ran.

## 14. Resilient adaptive synthesis and labeled partial delivery (2026-12-25)

### Evidence and proven root causes (production request `2b5fcac5aa9d`)

- Reported production evidence: ~53,928 input tokens, 11 chunks; all 11 chunks
  eventually succeeded through dynamic reassignment, but hierarchical synthesis
  then failed with `context_length` and `rate_limit` errors across the eligible
  models. Total runtime was ~77s, Telegram delivery was skipped, and delivery
  was not confirmed. The subsequent Model Testing run was not assumed to fix
  synthesis.
- **Learned context limits were lost between stages.** `model_budget` reductions
  after a `context_length` failure were local to ONE `_execute_large_batches`
  call. The synthesis stage started fresh from the static safe budget, so a
  model that had already rejected an oversized chunk could be sent an oversized
  synthesis payload again. 404/auth exclusions were also local to each queue
  call. Verified in source.
- **Synthesis sizing did not use full per-model synthesis budgets.** The final
  merge decision compared the payload with the maximum map budget across the
  static pool and ignored the reduce system prompt and reserved output tokens in
  that comparison. Hierarchical batching likewise targeted the maximum static
  budget, not the budgets of currently available compatible models. A payload
  could therefore be too large for the actually available model or be refused
  instead of being split earlier. Verified in source.
- **Rate-limit recovery could not wait past the 10s chunk cap.** Provider default
  cooldown is 60s. After chunks spent 429 failures, synthesis could find every
  candidate cooling down; its shared wait cap (10s) was shorter than the
  cooldown, so it failed even with request deadline budget remaining. Verified
  from constants and queue code.
- **Synthesis failure discarded completed work.** `_summarize_large` re-raised any
  synthesis error and `summarize_history` returned `success=False` with no text,
  discarding all successful chunk summaries instead of delivering a labeled
  partial result. Verified in source.
- **No-progress/no-total-request detection.** Hierarchical merging had a
  4-level depth cap but no total synthesis request bound and no check that a
  reduction level actually reduced the outputs. Verified in source.
- Raw Render/provider logs were not available in this workspace, so the exact
  per-call model sequence and provider error payloads for `2b5fcac5aa9d` remain
  unverified. The code-level causes above are proven; the ordering of failures
  is inferred from the reported categories and is not claimed as observed.

### Implementation

- `backend/services/history_ai_service.py`:
  - Added request-scoped `_LargeContextState` shared by the chunk stage, final
    synthesis and every reduction level. Learned model input budgets and
    404/auth exclusions persist across stages; chunk processing is never
    restarted. `_execute_large_batches` accepts optional state, synthesis budget
    overrides, a request-deadline-only wait mode for synthesis, a total call
    limit and group-size metadata while remaining the single dynamic queue.
  - Added `_model_synthesis_payload_tokens`: per-model synthesis input budget
    derived from that model's context limit minus the actual reduce system
    prompt and reserved output tokens, with the same 15% safety margin and any
    learned reduction. No oversized synthesis payload is assigned to a known
    incompatible model.
  - Reworked `_synthesize_large`: final single merge only when a compatible
    candidate's full budget fits; otherwise chronologically split intermediate
    summaries into token-bounded groups sized for currently eligible compatible
    models, reduce groups through the same dynamic queue, then merge reduced
    outputs. Rate limits reassign or wait within the remaining request deadline
    using existing ProviderManager cooldowns; context-length errors reduce that
    model's learned budget and split/retry through the queue. Bounded by
    4 reduction levels, 3 attempts per item, total synthesis request limit,
    queue call/split limits and the request deadline, with explicit no-progress
    detection when outputs do not shrink.
  - Partial fallback: when complete synthesis still fails after all chunks
    succeeded, `_assemble_partial_summary` builds a clearly labeled
    `Partial summary` from every successful chunk summary in chronological
    order, states the merge failure category, and never claims a complete
    merge. No failed section is silently omitted. The result carries
    `partial=true`, `synthesis_status=partial` and `synthesis_error`.
  - Observability: synthesis stage logs (`AI_LARGE_CONTEXT_SYNTHESIS`, `_DONE`,
    `_PARTIAL`, `_WAIT`) include request id, stage, group count/sizes,
    estimated input/output tokens, target budget, provider/model calls,
    reduction depth, retry reason, cooldown seconds, remaining budget and
    synthesis/hierarchical status without logging content or credentials.
  - Preserved the existing capacity refusal when no Model Testing candidate is
    available and the legacy single-request path is over capacity.
- `backend/ai/latency.py`: allow-listed `synthesis_error`, `partial_summary`,
  `estimated_output_tokens`, `cooldown_s`, `remaining_s`, `reduction_depth`,
  `group_count`, `group_size`, `target_budget`.
- `backend/bot/handlers/ai_unified.py`: reads synthesis status from the
  completed `summarize_history` tool result, records `synthesis_status` /
  `partial_summary` separately from delivery, and logs final delivery
  confirmation/outcome with synthesis status. Provider success, synthesis
  failure and Telegram delivery failure remain distinct.

### Tests and results

- `tests/test_large_context_processing.py` expanded from 34 to **44 tests** with
  10 new regressions covering: all chunks succeed then synthesis fails once and
  recovers without rerunning chunks; full per-model synthesis budget and
  hierarchical reduction; synthesis context-length reduction without repeating
  the oversized payload; multiple providers returning 429 with bounded wait and
  recovery; hierarchical dynamic reassignment reusing completed reductions;
  no-progress bounded termination with labeled partial summary; fallback-disabled
  and untested model exclusion from synthesis; chronological labeled partial
  delivery without restarting chunks; small request unchanged; partial summary
  with confirmed Telegram delivery keeping synthesis and delivery status
  separate.
- `tests/test_large_context_processing.py`: **44 passed**.
- `tests/test_history_capacity.py` + `tests/test_large_context_processing.py`:
  **62 passed**.
- Focused regression run (history AI tools, history capacity, latency
  instrumentation, candidate pool, Model Testing results/snapshot, automatic
  fallback contract/model, task routing reliability, provider fallback traffic,
  chat interaction modes, large-context processing): **340 passed**.
- `python3 -m compileall -q backend tests` and `git diff --check`: passed.

### Remaining verification gaps

- No live Render/Telegram/provider access here; real provider cooldown lengths,
  actual synthesis payload tokenization versus model limits, production latency
  and confirmed live Telegram delivery remain unverified.
- `tests/test_model_tester.py` still cannot be collected offline because
  `fastapi` is absent; related Model Testing result/snapshot tests passed.

### Concise live verification procedure (1,000-message summary)

1. Confirm Model Testing completed and the eligible tested models are visible in
   the AI status panel; keep Automatic Fallback in the intended mode.
2. In a test chat with ~1,000 recent text messages, send `Nova summarize the
   last 1000 messages` and capture the request id from `AI_EXEC_TRACE`.
3. Check `AI_LARGE_CONTEXT_ACTIVATED`, `AI_LARGE_CONTEXT_CALL` (chunk and merge
   stages), `AI_LARGE_CONTEXT_SYNTHESIS`/`_DONE`/`_PARTIAL`/`_WAIT` and
   `AI_LARGE_CONTEXT_TRACE` for request id, chunk/group counts, budgets, model
   assignments, retries, cooldowns and remaining time. Confirm no private text
   appears in logs.
4. Confirm the Telegram message is either the complete merged summary, or a
   clearly labeled `Partial summary` with all sections in chronological order
   and a stated `synthesis_error`.
5. Confirm `AI_EXEC_TRACE stage=telegram_response` reports
   `delivery_confirmed=true` and `delivery_outcome=confirmed` only when the
   Telegram message was actually accepted; a failed delivery must stay
   `delivery_confirmed=false` while synthesis status remains separate.

---

# Follow-up — Appearance Video Attached Directly to Panel (2026-12-28)

- **Root cause:** the prior flow unconditionally saved every selected video to
  the owner's Saved Messages (`send_file("me", ...)`), then obtained the Helper
  Bot's media reference by forwarding that saved message and relaying/fetching
  the forwarded copy (`telegram_file_id`), with Menu opens able to schedule
  repair that saved another copy. The inline-query path could also fall back to
  a plain text panel and treat that as success, so the panel appeared without
  the video.
- **Fix:** removed the Saved Messages send/forward/relay implementation and
  its persisted fields/`APPEARANCE_VIDEO_DELIVERY` switch. The Helper Bot now
  uses only its supported direct upload (`messages.UploadMediaRequest` with
  `InputPeerEmpty` and `InputMediaUploadedDocument`), which creates no chat
  message; only the Helper `InputDocument` is cached and persisted in the
  existing `bot_settings` JSON document `appearance_media_refs:v1` (no schema
  change; legacy reads keep only the Helper ref). The inline result attaches
  that document and the existing keyboard to the same `InputBotInlineMessageMediaAuto`
  panel message in the originating chat. Menu reuses/edits the panel and never
  starts uploads; missing/expired/rejected references show a bounded
  "Video preview is not attached" notice with the keyboard instead of silently
  accepting text-only delivery, and rejection refreshes via one bounded direct
  upload outside the inline window. Selection changes invalidate old
  references and panels; concurrent writers use revision-checked persistence.
- **Menu/lifecycle:** `misc.py` sends the panel first and deletes the Menu
  command only after success; failure keeps the command with a visible fallback
  edit and buttons. `lifecycle.py` uses per-chat locks (global lock only for
  state), applies Appearance on reuse, and replaces panels when delivery state
  changes. `inline_sender.py` serializes per-chat reuse/create; `inline_engine.py`
  retries media rejection once with a text fallback that carries the bounded
  error notice and schedules direct refresh; `panels.py` forwards the
  configured input timeout; `supervisor.py` loads the persisted Helper ref at
  boot.
- **Tests:** `tests/test_appearance_media_menu_flow.py`   was rewritten as a
  16-test end-to-end rig over the real selection handler, service, persistence,
  Menu, inline engine, lifecycle and callback router with recording fake
  Telegram clients that fail on any Saved Messages send/forward/relay: direct
  upload selection, panel+video+keyboard in the originating chat, repeated and
  concurrent Menu reuse with zero media work, callbacks on the media panel,
  restart with persisted Helper ref, restart without ref bounded error plus
  direct recovery, inline media-result rejection refresh, media-click rejection
  refresh, slow preparation not blocking inline response, unchanged image photo
  preview, selection replacement, failed preparation never showing old media,
  stale scheduled persistence, legacy Saved-Messages-reference rejection, failed
  panel creation fallback, and absence of the old relay path.
  `tests/test_appearance_video.py` was updated to direct-upload-only
  expectations with bot-scoped document and bounded error assertions. Focused
  run of the two files: **47 passed**; combined Appearance, inline-panel,
  callback/lifecycle and architecture-doc regression run: **624 passed**.
- **Live gap:** no live Telegram/Render credentials in this environment; real
  inline document rendering/playback, `file_reference` expiry and production
  deployment remain unverified live.
