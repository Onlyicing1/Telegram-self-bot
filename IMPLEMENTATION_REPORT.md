# Implementation Report — Appearance Video Inline Result Rejection

Date: 2026-12-28

Repository: `Onlyicing1/Telegram-self-bot` (LifeOS)

Baseline: `origin/main` `b515bf1d9d4d0b4b5b813ad72b029b3854fe980c`
(forward work only; no reset, clean, force push or history rewrite).

Status: Implemented and verified with local tests. NOT verified against live
Telegram or a deployment.

## 1. Proven root cause

1. `backend/services/appearance_service.py::_as_video_result` declared the
   real byte length of the selected MP4 and its JPEG thumbnail in
   `InputWebDocument.size`. Telegram's `messages.setInlineBotResults` validates
   the declared web-document size and rejected the answer with
   `400 WEBDOCUMENT_SIZE_TOO_BIG` (`WebdocumentSizeTooBigError`) before fetching
   any URL. Telegram's official Bot API/TDLib implementation always sends
   `size=0` for inline web documents, and this repository's existing photo
   result already did the same.
2. `backend/helper/inline_engine.py` did not classify `WebdocumentSizeTooBigError`
   as a media-result rejection, and the generic text-token check did not match
   its message. The exception was re-raised, the router answered `event.answer([])`,
   and `PanelLifecycleManager.create_panel` returned `success=False, msg_id=0`.

This matches the supplied production traceback (`await event.answer(built)`),
the two failed `Menu` attempts, the zero-result lifecycle report, and the live
`READY` heartbeat.

## 2. Implementation

### Video web document metadata (`backend/services/appearance_service.py`)

- `_as_video_result` now sends `size=0` for both the `content` MP4
  `InputWebDocument` and the `thumb` JPEG `InputWebDocument`. This matches the
  existing `_as_photo_result` and TDLib's official inline-result construction,
  and stops declaring an unverified full byte count at
  `messages.setInlineBotResults` time.
- MIME types remain `video/mp4` and `image/jpeg`. The video attributes still
  come from the sniffed MP4 (`DocumentAttributeVideo(duration, w, h,
  supports_streaming=True)`). The caption and inline keyboard still ride on the
  same `InputBotInlineMessageMediaAuto` result.
- Video size bounds (`MAX_VIDEO_BYTES = 20 MB`), original-byte preservation,
  private Storage boundaries, versioned URLs, RAM cache behavior and HTTP
  routes/validators are unchanged.
- The real byte length is still enforced by the HTTP route and by the existing
  20 MB upload/prepare checks; it is simply no longer declared to Telegram.

### Media rejection fallback (`backend/helper/inline_engine.py`)

- Added `WebdocumentSizeTooBigError`, `WebdocumentInvalidError`,
  `WebdocumentMimeInvalidError`, `WebdocumentUrlEmptyError` and
  `WebdocumentUrlInvalidError` to `_MEDIA_RESULT_ERRORS`.
- A rejected video result now takes the existing bounded fallback path: the
  Helper answers with the preserved text panel carrying a clear
  `Video preview failed: ...` notice (bounded to 240 characters) and the
  original inline keyboard, records `ok=False`, and the panel lifecycle
  succeeds instead of returning zero results.

### Constraints preserved

- No Saved Messages usage, messages, forwarding, relaying or reference
  extraction.
- No `messages.uploadMedia`, `InputDocument`, File ID or direct Telegram
  upload path restored.
- Video is not sent as a separate message; one inline result carries media and
  keyboard.
- No second Telegram client, update loop, scheduler, executor or listener.
- Self remains coordinator of the selection; Helper remains owner/sender of its
  inline panel.
- No Supabase access/schema/SQL change, no `DATABASE_ARCHITECTURE.md` change,
  no Render configuration change, no deployment.

## 3. Tests

Added/updated in `tests/test_appearance_video.py`:

- Video result metadata now asserts `content.size == 0`, `thumb.size == 0` and
  that the declared size is not the MP4 length.
- New TL-shape test serializes a real
  `functions.messages.SetInlineBotResultsRequest` with the built result and
  checks URL, MIME types, video attributes, single result with keyboard and no
  direct Telegram upload.
- New large-MP4 test (5.4 MB, under 20 MB) verifies `size=0`, stable URL,
  single upload/Storage read, no new upload/read on repeated Menu opens.
- New `WebdocumentSizeTooBigError` test verifies classification, bounded text
  fallback with keyboard, no URLs in text, `ok=False` recorded, Helper/self
  never upload/send media, and full panel lifecycle success with inline
  identity.
- Selection-change test also asserts `size=0` on the new version result.
- Existing image preview suites remain unchanged and pass.

Commands run locally with installed Telethon 1.43.0 from `/tmp/pydeps`:

- `PYTHONPATH=/tmp/pydeps:. python3 -m pytest -q tests/test_appearance_video.py`
  → 30 passed.
- `PYTHONPATH=/tmp/pydeps:. python3 -m pytest -q tests/test_appearance_video.py tests/test_appearance_ui.py tests/test_appearance_image_cache.py tests/test_appearance_gallery.py tests/test_appearance_delivery.py`
  → 172 passed.
- Broader panel/media tests, full suite, `compileall` and `git diff --check`
  results are recorded in the delivery summary below/final report.

## 4. Unverified limitations

- No live Supabase Storage or Telegram access was available. The selected MP4
  at the exact failure timestamps, Telegram's acceptance of the corrected
  result, and the server-side numeric threshold for the declared size check are
  unverified.
- No deployment was performed. Production acceptance can only be confirmed
  after a deployed `Menu` open with the real Telegram account and Helper Bot.

## 5. Preserved documented AI latency example

This example predates this task (commit `5c22f99`) and is kept because
`tests/test_ai_latency_instrumentation.py` parses this exact line:

```
AI_LATENCY_TRACE id=9f3a1c7d2e40 outcome=success total_ms=1619.8 stage_count=11 dropped=0 skipped=0 provider=gemini model=gemini-2.5-flash provider_calls=2 provider_retries=0 tool_calls=0 db_calls=6 db_ms=48.2 stages=telegram_update:1.8:ok,semaphore_wait:0.3:ok,config_load:12.4:ok,telegram_context:41.6:ok(messages=10),ai_history_restore:26.7:ok(depth=1,count=50),context_build:1.2:ok(depth=1),prompt_build:8.9:ok(depth=1),provider_request:1498.3:ok(depth=1,attempt=1,call=primary),conversation_update:0.6:ok(depth=1),ai_engine:1536.9:ok,telegram_delivery:26.8:ok(chunks=1)
```

Top-level stages: 1.8 + 0.3 + 12.4 + 41.6 + 1536.9 + 26.8 = 1619.8 =
`total_ms`. Nested stages are inside `ai_engine`:
26.7 + 1.2 + 8.9 + 1498.3 + 0.6 = 1535.7 <= 1536.9.
