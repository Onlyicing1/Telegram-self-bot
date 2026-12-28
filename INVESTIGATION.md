# Investigation: Appearance Video Inline Result Rejection

Date: 2026-12-28

Repository: `Onlyicing1/Telegram-self-bot`

Inspected baseline: `origin/main` `b515bf1d9d4d0b4b5b813ad72b029b3854fe980c`
(`fix: add HTTP caching validators for Appearance video delivery`), which was
the live Render deployment `dep-dcpc67vb9u1s7387p100`.

## 1. Supplied production evidence

- Self and Helper were connected, `runtime_state=READY`.
- Two consecutive `Menu` opens failed at `2026-12-28 20:36:39.259 UTC` and
  `2026-12-28 20:36:56.314 UTC`.
- Both raised
  `telethon.errors.rpcerrorlist.WebdocumentSizeTooBigError: Webdocument is too big! (caused by SetInlineBotResultsRequest)`
  at `backend/helper/inline_engine.py` `await event.answer(built)`.
- The lifecycle then reported zero results and `create_panel` returned
  `success=False, msg_id=0`.
- A previously inspected selected MP4 was approximately 5.27 MB. Its identity
  at the exact failure timestamps is NOT established; it is not treated as
  proof of the trigger.

## 2. Repository trace at baseline `b515bf1`

### Selection and URL

- `backend/services/appearance_service.py` keeps the selected object key in
  `panel_settings` (`appearance_preview_image_key`) and enable flag
  (`appearance_preview_enabled`). MP4 bytes stay in private Supabase Storage
  under `appearance/preview/<uuid>.mp4`.
- `install_video` / `validate_video` accept only MP4, up to
  `MAX_VIDEO_BYTES = 20 * 1024 * 1024`, preserving original bytes.
- The selected MP4 and JPEG poster are held in one bounded process-local cache
  (20 MB + 512 KB). Repeated panel opens use the cached entry without another
  Storage download or upload.
- Versioned URLs:
  `{PUBLIC_BASE_URL or RENDER_EXTERNAL_URL}/appearance/video/{token}/file.mp4`
  and `.../thumb.jpg`. The token is the immutable Storage key token.

### Inline video result construction

`appearance_service.apply_to_inline_results` rebuilds the panel result through
`_as_video_result`:

- `InputBotInlineResult(type="video")` with `content` and `thumb`
  `InputWebDocument` objects and `InputBotInlineMessageMediaAuto` carrying the
  caption and the existing inline keyboard on the same message.
- Content: `mime_type="video/mp4"`, one `DocumentAttributeVideo` from sniffed
  container metadata (`duration`, `w`, `h`, `supports_streaming=True`).
- Thumb: `mime_type="image/jpeg"`, `attributes=[]`, a generated 320x180 JPEG.
- **Defect 1:** `content.size = len(entry["data"])` and
  `thumb.size = len(entry["thumb"])` (real byte lengths). The existing photo
  path `_as_photo_result` instead sends `size=0` for both documents.
- `inline_engine._inline_router` calls `await event.answer(built)`.
- `_MEDIA_RESULT_ERRORS` and `is_media_result_rejection` classify only specific
  photo/media error names or RPC error text containing `THUMB`, `PHOTO`,
  `VIDEO` or `FILE_REFERENCE`. **Defect 2:** `WebdocumentSizeTooBigError` is
  absent, and its text does not contain those tokens, so the exception was
  re-raised to the outer handler, which answered `event.answer([])`. That
  produces zero inline results, and `PanelLifecycleManager.create_panel` reports
  `success=False, msg_id=0`.

## 3. Public protocol documentation and reference implementation

- `https://core.telegram.org/method/messages.setInlineBotResults` lists the
  RPC error `400 WEBDOCUMENT_SIZE_TOO_BIG — Webdocument is too big!` on the
  failing method. The method takes `Vector<InputBotInlineResult>`.
- `https://core.telegram.org/constructor/inputWebDocument` defines
  `inputWebDocument#9bed434d url:string size:int mime_type:string attributes:Vector<DocumentAttribute>`.
  `size` is documented only as "Remote file size".
  `https://core.telegram.org/type/InputWebDocument` describes it as a document
  that Telegram servers will download from the URL.
- Telegram's official Bot API server (TDLib,
  `InlineQueriesManager::get_input_bot_inline_result` in
  `tdlib/td/td/telegram/InlineQueriesManager.cpp`) constructs BOTH inline
  web documents with `size = 0`:
  `inputWebDocument(thumbnail_url, 0, thumbnail_type, ...)` and
  `inputWebDocument(content_url, 0, content_type, ...)`.
  For `type="video"` it requires `video/mp4` (or `text/html`), sets
  `DocumentAttributeVideo` from width/height/duration, and adds
  `DocumentAttributeFilename`.
- Public docs do NOT state a numeric threshold for the declared
  `InputWebDocument.size` check in `setInlineBotResults`. No numeric limit is
  assumed here. The verified fact is that the official implementation never
  declares the real byte count (it sends `0`), while this repository declared
  the full MP4 length and production rejected the call with
  `WEBDOCUMENT_SIZE_TOO_BIG` before the URL could be fetched.

## 4. Root cause

Proven from repository source plus supplied production evidence:

1. The video inline result declared the full MP4 byte length in
   `InputWebDocument.size`, unlike the repository's photo result and Telegram's
   own TDLib/Bot API implementation (both send `size=0`). Telegram validates
   that declared value inside `messages.setInlineBotResults` and rejects it
   with `WEBDOCUMENT_SIZE_TOO_BIG`.
2. Because `WebdocumentSizeTooBigError` was not classified as a media rejection,
   the router re-raised it, answered with zero results, and the panel lifecycle
   failed with `success=False, msg_id=0` instead of showing a bounded fallback.

## 5. Not verified without external access

- The live selected object's exact bytes, identity and size at the failure
  timestamps.
- Whether Telegram accepts the corrected result for the real account/Helper Bot
  (requires live Telegram access).
- The exact server-side numeric threshold for the declared size check.
- Any production behavior after deployment; no deployment was performed.
