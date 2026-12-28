# Implementation Report — Appearance Video HTTP Delivery Bandwidth Fix

Date: 2026-12-28

Repository: `Onlyicing1/Telegram-self-bot` (LifeOS)

Baseline: `origin/main` `971df53ace8717f1d94c3b9f60575851b955e20a`
(forward work only; no history rewrite, merge, reset or force push).

Status: Implemented and verified with local tests. Not yet verified on live
Telegram, Render production traffic or deployment.

## 1. Diagnosis

Production evidence supplied for the live deployment:

- Selected Appearance MP4 size: 2,484,935 bytes.
- First five-minute window after deployment: `other_http_out_bytes=3487163`,
  `telegram_self_out_bytes=101904`, `telegram_helper_out_bytes=7864`,
  `telegram_self_in_bytes=2346928`, `telegram_media_payload_out_bytes=0`,
  `telegram_download_payload_in_bytes=0`, method
  `telethon_transport+http_body`, coverage partial (excludes TCP/TLS/DNS
  retransmissions).
- `telegram_self_in_bytes` is inbound and does not explain outbound bytes.
- Render request logs queried for `/appearance/video/*` returned no entries.
- The daily bandwidth metric includes pre-deployment traffic.

The exact production route was not directly identified by the supplied
telemetry. The existing egress classifier maps all Appearance media paths to
the generic `spa` label, so the five-minute report could not show route,
method, status, partial/full response or 304 cache outcomes.

Confirmed code findings at the live baseline:

- The video URL is stable and versioned:
  `{base}/appearance/video/{<uuid-token>}/file.mp4`; the token changes only
  when a new video is uploaded/selected. There are no timestamps, random
  query parameters or cache-busting values.
- Repeated Menu/category opens reuse the existing Helper inline message and do
  not upload or re-read Storage.
- The video route already handled `HEAD` correctly (empty body) and `Range`
  correctly (`206` only requested bytes, `416` for invalid ranges).
- The video route lacked `ETag` and `Last-Modified` and ignored
  `If-None-Match` / `If-Modified-Since`. A revalidation request therefore
  always returned the complete MP4 (`200`) or a requested range (`206`), never
  `304` without a body.
- A new inline video result (after close/reopen, selection change, or first
  open after restart) reuses the same stable URL, so Telegram could only avoid
  a full transfer through HTTP caching/conditional requests; the server
  supplied no validators for that.
- `backend/runtime/supervisor.py` still called the removed
  `appearance_service.load_video_refs()`, producing the reported
  `Appearance video reference restore failed: AttributeError` warning. It was
  obsolete direct-Telegram-reference code and not a bandwidth cause.

## 2. Implementation

### HTTP caching and validators (`backend/web/app.py`)

- Added strong immutable validators per version and kind:
  `ETag: "appearance-video-<version>"` and
  `ETag: "appearance-thumb-<version>"`.
- Added `Last-Modified` from the stored object's `created_at`, stable across
  restarts for the same immutable object.
- Added conditional request handling before Range evaluation:
  - `If-None-Match`: exact, weak (`W/`), comma-separated list and `*`.
  - `If-Modified-Since`: used only when `If-None-Match` is absent; invalid
    dates are ignored.
  - Matching requests return `304` with validators and cache headers, zero
    body bytes, no egress reservation and no admission slot.
- `HEAD` returns headers/validators with an empty body and no egress
  reservation.
- `GET` Range still returns `206` with exact bytes, `Content-Range`,
  `Content-Length`, `ETag`, `Last-Modified` and immutable cache headers.
- Invalid or unsupported Range still returns `416` with
  `Content-Range: bytes */<size>` and now also includes the validators.
- Thumbnail route supports the same validators and conditional `304`.
- Existing outbound policy/admission and bounded RAM cache remain unchanged.

### Stable metadata (`backend/services/appearance_service.py`)

- The bounded video cache entry now keeps the Storage object's `created_at`
  so `Last-Modified` is stable without re-listing Storage on every request.
- No URL construction, preparation, selection, panel lifecycle or upload
  logic changed.

### Bounded route diagnostics (`backend/services/appearance_service.py`)

- Added fixed-vocabulary aggregate counters flushed at most once per 300 s
  window on request activity (no new timer, task or scheduler):
  route (`video`/`thumb`/`other`), method, status, response bytes, response
  kind (`full`/`partial`/`none`), cache outcome (`200`/`206`/`304`/`error`)
  and request count.
- Keys are bounded (at most 64 combinations). No URL, version token, query
  parameter, credential or per-request log line is emitted.

### Obsolete startup call (`backend/runtime/supervisor.py`)

- Removed the `appearance_service.load_video_refs()` block and its warning
  path. The valid `restore_video_selection_at_startup()` call remains.

### Unchanged constraints

- No Saved Messages send/forward/relay/repair path.
- No direct Telegram `uploadMedia` / `InputDocument` / File ID path restored.
- No second Telegram client, update loop, scheduler, executor or supervisor.
- No Telegram update-type disabling.
- No Supabase schema change, SQL execution,
  `DATABASE_ARCHITECTURE.md` modification or Render configuration change.
- No unrelated AI, Save or media-analysis behavior changed.

## 3. HTTP behavior before and after

| Request | Before | After |
|---|---|---|
| `GET` unchanged video | `200`, full 2.48 MB body, no validators | `200`, full body with `ETag`, `Last-Modified`, immutable `Cache-Control` |
| `GET` with matching `If-None-Match` | `200`, full body | `304`, no body, no egress reservation |
| `GET` with matching `If-Modified-Since` | `200`, full body | `304`, no body |
| `HEAD` | headers, no body | headers + validators, no body |
| `GET` Range | `206`, requested bytes | `206`, requested bytes + validators |
| Invalid Range | `416` | `416` + validators |
| Matching conditional + Range | Range ignored, `200`/`206` body | `304`, no body (conditional evaluated first) |

## 4. Tests and actual results

Added focused regression tests in `tests/test_appearance_video.py`:

- repeated panel opens with the same selected video reuse the same stable
  video/thumbnail URLs, with no extra upload or Storage download; close/reopen
  also reuses the same URLs;
- changing the selected video produces a different versioned URL and the old
  route returns `404` (existing test retained);
- `HEAD` returns headers without a video body and without egress reservation;
- valid Range returns `206` with only requested bytes; invalid/unsupported
  Range returns `416`;
- matching `If-None-Match` (exact, weak, list, `*`) and `If-Modified-Since`
  return `304` without body or egress reservation; non-matching conditional
  returns full body; `If-None-Match` takes precedence;
- validators and immutable cache headers are present on `200`, `206` and
  `304`;
- existing panel composition and inline keyboard tests remain green;
- existing source-wide test confirms no Saved Messages or direct Telegram
  upload/reference path is present;
- new test confirms the obsolete `load_video_refs` startup call is absent;
- bounded diagnostics test confirms route/method/status/bytes/kind/cache
  counters and absence of URL/token data.

Actual results:

- Focused Appearance/egress suites: **203 passed**.
- Broader Appearance, panel, media, egress and bandwidth suites: **396 passed**.
- Full suite `python3 -m pytest -q`: **9015 passed, 27 skipped** (196 s).
- `python3 -m compileall -q backend tests`: exit 0.
- `git diff --check`: exit 0.

## 5. Limitations and remaining verification

- No live Telegram verification: it is NOT proven that Telegram sends
  conditional headers or reuses its HTTP cache across inline movie deliveries.
  The server now supports conditional revalidation correctly; actual
  Telegram-side caching/revalidation behavior remains unverified.
- No live Render deployment or request-log inspection from this workspace, so
  the exact field cause of the 3,487,163 outbound bytes and post-fix bandwidth
  are not measured. After deployment, inspect `[APPEARANCE_HTTP]` aggregate
  lines and Render request metrics for `/appearance/video/*`.
- The diagnostics counters are process-local and reset on restart, matching
  the existing attribution model.
- No bandwidth reduction is claimed from local tests alone.
