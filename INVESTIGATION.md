# Investigation and Handoff: Appearance Video HTTP Delivery Bandwidth

Date: 2026-12-28

Repository: `Onlyicing1/Telegram-self-bot`

Inspected live baseline: `origin/main` `971df53ace8717f1d94c3b9f60575851b955e20a`
(`Merge main into fix/appearance-video-attachment`, Render deploy
`dep-dcpbocvb9u1s7386uvs0`, live 2026-12-28 19:46:26 UTC).

## 1. Production evidence and what it proves

The selected Appearance MP4 is 2,484,935 bytes.

The first five-minute attribution window after the live deployment reported:

- `other_http_out_bytes=3487163`
- `telegram_self_out_bytes=101904`
- `telegram_helper_out_bytes=7864`
- `telegram_self_in_bytes=2346928` (inbound, not proof of outbound cause)
- `telegram_media_payload_out_bytes=0`
- `telegram_download_payload_in_bytes=0`
- method `telethon_transport+http_body`, `coverage=partial` (TCP/TLS/DNS
  retransmissions excluded).

Render request logs queried for `/appearance/video/*` returned no entries.
The daily bandwidth metric includes traffic before the deployment and is not
proof of this deployment's cause.

Conclusion from production evidence: the 3,487,163 outbound HTTP bytes are a
strong lead but the exact route and response breakdown were NOT directly
proven by the supplied telemetry. The live application egress classification
also maps `/appearance/video/*` to the generic `spa` route class, so the
five-minute report could not identify the route, method, status, range or
304 outcome. The delivery path was therefore inspected in code and hardened,
and bounded route-specific diagnostics were added.

## 2. Traced current implementation (baseline `971df53`)

### Selection and persistence

- `backend/services/appearance_service.py` stores the selected object key in
  the existing `panel_settings` row (`appearance_preview_image_key`) plus the
  enable flag (`appearance_preview_enabled`). No new table or schema exists.
- Gallery objects live under the private Supabase Storage prefix
  `appearance/preview/`. `install_video` validates the MP4 container, uploads
  the original bytes to a new UUID key `appearance/preview/<uuid>.mp4`, then
  persists that key. The original bytes are never transcoded.
- `restore_video_selection_at_startup()` restores process-local selection
  state once at boot from the already-loaded settings cache.

### Runtime state and preparation

- The selected MP4 and its JPEG poster are held in one bounded process-local
  cache (`_VIDEO_CACHE`, budget = 20 MB + 512 KB). At most one selected
  version is cached.
- `_ensure_video_cache` downloads the selected Storage object at most once per
  active version under a per-version lock. Upload/selection persists the same
  bytes into memory, so repeated panel opens normally perform no Storage read,
  no upload and no Telegram upload.
- `prepare_video_delivery` and `_video_delivery_from_cache` are the only
  preparation paths used by panel rendering.

### URL construction

- `telegram_video_url(version)` returns
  `{PUBLIC_BASE_URL or RENDER_EXTERNAL_URL}/appearance/video/{version}/file.mp4`.
- `telegram_video_thumb_url(version)` returns
  `{PUBLIC_BASE_URL or RENDER_EXTERNAL_URL}/appearance/video/{version}/thumb.jpg`.
- `version` is the 32-hex token embedded in the immutable Storage key. It
  changes only when a new video is uploaded/selected. There is no timestamp,
  random query parameter or cache-busting value on the video URL.
- Repeated opens, edits and same-version replacement/resend use the identical
  URL.

### HTTP routes

`backend/web/app.py` registers before the SPA fallback:

- `GET/HEAD /appearance/video/{version}/file.mp4`
- `GET/HEAD /appearance/video/{version}/thumb.jpg`

Both routes serve only the currently selected, enabled MP4 version and never
proxy arbitrary Storage keys. Traffic uses the existing outbound policy,
emergency admission and bandwidth ledger.

Before the fix:

- `Cache-Control: public, max-age=31536000, immutable` was present.
- `Accept-Ranges: bytes` was present for the video.
- `HEAD` returned headers with an empty body.
- `Range` returned `206` with only the requested bytes; malformed, multi-range
  and unsatisfiable values returned `416`; suffix and open-ended ranges worked.
- The endpoint already answered from RAM and did not perform duplicate reads
  or duplicate response writes.
- **Missing:** no `ETag`, no `Last-Modified`, and no handling of
  `If-None-Match` / `If-Modified-Since`. A conditional request therefore
  always received `200` with the complete MP4 body (or `206` for a Range).
  The client had no way to revalidate an unchanged version and receive `304`.

### Helper inline result and panel lifecycle

- `apply_to_inline_results` builds one `InputBotInlineResult(type="video")`
  whose `content` is an `InputWebDocument` pointing at the stable MP4 URL and
  whose `thumb` points at the JPEG URL. The caption and existing inline
  keyboard ride on the same `InputBotInlineMessageMediaAuto` message. No
  direct Telegram upload/document reference and no Saved Messages path exist.
- Repeated `Menu` / category opens reuse the existing panel through the Helper
  Bot's inline edit (`PanelLifecycleManager.try_reuse_panel`); they do not
  create a new inline result.
- A new inline result (and therefore a new Telegram decision about fetching
  the URL) is created when the panel is closed and reopened, when the selected
  video changes, when reuse is unavailable, or on the first open after a
  process restart (the on-screen delivery state is process-local).
- Every such new inline result uses the same stable URL for the same selected
  video. The video URL was never regenerated per open.

### Startup warning

`backend/runtime/supervisor.py` still called
`appearance_service.load_video_refs()` after the correct
`restore_video_selection_at_startup()` call. That method no longer exists
(removed with the old direct Telegram reference path), which produced the
reported `Appearance video reference restore failed: AttributeError` warning.
This warning was not a bandwidth cause; the obsolete call was removed.

## 3. Confirmed code defect and fix

Confirmed defect: the immutable video versions lacked HTTP validators and
conditional-response handling. Any client revalidation of the unchanged URL
(including repeat inline delivery after a panel is recreated) was forced to
receive the complete 2,484,935-byte body again, and production telemetry had
no route-specific breakdown to prove or disprove that path.

Implemented in `backend/web/app.py`:

- Strong immutable `ETag` per version and kind
  (`"appearance-video-<version>"`, `"appearance-thumb-<version>"`).
- Stable `Last-Modified` derived from the stored object's `created_at`
  (captured into the bounded cache entry; same value across restarts for the
  same object).
- Conditional evaluation before Range processing:
  - `If-None-Match` supports exact, weak (`W/`), comma lists and `*`.
  - `If-Modified-Since` is used only when `If-None-Match` is absent.
  - A match returns `304` with `ETag`, `Last-Modified`, `Cache-Control`
    (`public, max-age=31536000, immutable`), `Accept-Ranges` and
    `X-Content-Type-Options`, with zero body bytes, zero egress reservation
    and zero admission.
- `HEAD` never sends body bytes; it returns the validators and headers.
- Valid Range requests still return `206` with exact bytes and `Content-Range`;
  invalid/unsupported ranges still return `416` and now also include the
  validators.
- Thumbnails support the same validators and `304` behavior.

Implemented in `backend/services/appearance_service.py`:

- Cache entries remember the Storage object's `created_at` for stable
  `Last-Modified`; URLs and panel behavior are unchanged.
- Bounded per-route aggregate diagnostics (`[APPEARANCE_HTTP]`, flushed at
  most once per 300-second window on request activity, no new timer/task):
  fixed route (`video`/`thumb`/`other`), method, status, response bytes,
  response kind (`full`/`partial`/`none`), cache outcome (`200`/`206`/`304`/
  `error`) and request count. No URL, version token, query parameter or
  credential is logged.

Implemented in `backend/runtime/supervisor.py`:

- Removed the obsolete `load_video_refs()` call and its warning path.

## 4. Handoff and remaining verification

- Local focused, broader and full suites pass; see
  `IMPLEMENTATION_REPORT.md` for exact results.
- Live Telegram HTTP client behavior was NOT verified: it is not proven that
  Telegram sends `If-None-Match`/`If-Modified-Since` or caches the URL between
  inline messages. The endpoint now supports that behavior correctly, but only
  production requests can prove Telegram uses it.
- Render logs/deployment were not accessed from this workspace, so the exact
  field cause of the 3,487,163 bytes and the post-fix bandwidth are not
  measured here. After deployment, inspect `[APPEARANCE_HTTP]` aggregate lines
  and Render request logs for `/appearance/video/*`: expect `304` for
  unchanged revalidations, `200`/`206` byte totals matching actual delivered
  bodies, and no repeated full `200` for an unchanged selected version.
- No Saved Messages path, direct Telegram upload/reference path, second
  client, scheduler, executor, update loop, schema change, SQL, Render
  configuration change or unrelated feature change was introduced.
