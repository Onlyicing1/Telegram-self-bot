# Egress Guard v1 — Deployment Protection and Continuous Attribution

## 1. Investigation title and date

**Title:** Egress Guard v1 — outbound-bandwidth protection audit, deployment
readiness and continuous attribution review.
**Date:** 2026-11-29 (UTC).
**Stage:** the urgent deployment-protection stage recorded in `ROADMAP.md`.

## 2. Repository, branch and verified commit examined

| Item | Value |
|---|---|
| Repository | `Onlyicing1/Telegram-self-bot` |
| Branch | `main` |
| Base commit examined | `5fa81c3` (`docs: record verified B1 delivery commit`) |
| Remote `origin/main` at start of work | `5fa81c3` |
| Working tree at start of work | clean; one superseded local stash preserved (see §12) |

All statements below were re-checked against this source. Prior reports were
not trusted: the governor, the attribution module, the Render services, the
heartbeat integration, `render.yaml` and the tests were read directly.

## 3. Executive summary

The project **already has** a staged monthly outbound policy, an independent
4 GB monthly hard limit, a fail-closed persistent reservation ledger, Render
platform measurement with trust/staleness states, and an opt-in bounded
attribution layer with inbound/outbound and residual reporting.

**One verified protection gap remained:** the policy bounds a *month*, but
nothing bounded concurrent large transfers, so two big uploads could run at the
same time and turn an ordinary hour into an egress spike. Egress Guard v1 adds a
process-wide admission bound for large governed uploads (one in flight), on the
existing governor, with no new scheduler, worker or quota authority.

No NAT composition was established. No byte reduction is claimed. No quota
threshold, policy tier, schedule or feature was changed.

## 4. Scope and explicit non-goals

**In scope:** audit the existing governor and attribution; verify where the
real remaining risk is; add the smallest deployment-safety improvement; prove
it with tests; document deployment requirements.

**Non-goals (all honored):** changing quota thresholds/percentages/monthly
limits; disabling AI, media, Telegram, automation or Supabase; changing task
intervals or polling; adding a second scheduler/executor/lifecycle/quota
authority; socket or proxy interception; speculative dedupe/caching;
rewriting the governor; executing SQL; modifying `DATABASE_ARCHITECTURE.md`.

## 5. Methodology

1. Read the current governor, attribution module, Render bandwidth service,
   Render source diagnostic, heartbeat/supervisor wiring, `render.yaml` and all
   outbound-bandwidth tests.
2. Enumerated every `reserve_outbound_bytes(_sync)` call site and every path
   that transfers bytes without one.
3. Checked which operations can run concurrently and whether anything bounds
   them.
4. Carried forward the B1 evidence with its labels (§9) instead of re-deriving
   or overstating it.
5. Implemented only the verified gap and tested it offline.

## 6. Existing protection — what is actually there

### 6.1 Staged monthly policy (`outbound_bandwidth_service.py`)

Cumulative tiers, evaluated against the *higher* of Render's service month, the
governor ledger month and the persisted floor — never their sum:

| Tier | Threshold | What it denies (cumulative) |
|---|---|---|
| 50 % | 2,000,000,000 B | `automatic_media` (any media started by a scheduled occurrence) and unknown payloads |
| 60 % | 2,400,000,000 B | adds `bulk_media` (album/bulk transfers) |
| 70 % | 2,800,000,000 B | adds `provider_media` (Gemini OCR/STT, STT uploads) |
| 80 % | 3,200,000,000 B | adds `file_upload`, `reupload`, `storage_upload`, `media_forward` |
| 90 % | 3,600,000,000 B | adds `single_media` — effectively text only |

Text is exempt only when explicitly accounted **and** ≤ 32 KiB
(`TEXT_EXEMPT_MAX_BYTES`); an unclassified or oversized payload never inherits
the exemption. The tier never re-enables an action denied at a lower tier.

### 6.2 Independent 4 GB monthly hard limit

Separate from the capped tier scale, `MONTHLY_HARD_LIMIT_BYTES = 4,000,000,000`
refuses non-text payloads when:

- the effective month is already at/above the target
  (`monthly_egress_hard_limit_reached`);
- the proposed reservation would reach it
  (`monthly_egress_reservation_would_exceed_limit`);
- the monthly measurement is **unavailable**, **untrusted** or **partial**
  (three distinct reason codes).

The ledger month alone can prove the target was reached even when Render is
unavailable. Text is never blocked by this stop.

### 6.3 Measurement trust

Render's observation is trusted only when it is available, belongs to the
current UTC month, carries a `latest_data_at` that is not in the future and is
at most 3 hours old, and is not flagged partial. The policy snapshot is cached
for 300 s. The synchronous reservation path never starts an event loop: it
enforces the same decisions from the cached snapshot.

### 6.4 Persistent, fail-closed ledger

`panel_settings.outbound_bandwidth_state` holds daily/monthly windows plus a
`policy_floor` high-water mark in the same JSONB value. No database, a
malformed state, an unconfirmable write or a malformed floor all **deny**.
Reservations are taken before transfer and never refunded (conservative).
Writes are serialized by one process-wide lock and confirmed by re-read.

### 6.5 Governed seams (reservation before transmission)

| Path | Category |
|---|---|
| Deep Save single upload | `telegram_media` |
| Deep Save album member upload | `telegram_media` |
| File-name re-upload (rename) | `telegram_media` |
| Voice note | `telegram_media` |
| AI result attachment | `telegram_media` |
| Gemini OCR/STT and STT uploads | `provider_media` / `stt_upload` |
| Appearance Storage upload | `storage_upload` |
| Anti-Edit archive Storage upload | `storage_upload` |

### 6.6 Lifecycle integration (existing, not new)

The heartbeat refreshes the policy snapshot, calls the attribution tick (flush
or one bounded idle status) and runs the Render source diagnostic when enabled.
Startup logs a sanitized attribution status; shutdown flushes. No new task,
timer or loop exists.

## 7. Verified gaps

### G1 — No bound on concurrent large transfers (the deployment risk)

Nothing limited how many large uploads could be in flight. Two concurrent Deep
Saves, a Deep Save during an album upload, or a large rename during a save could
multiply instantaneous egress. The monthly ledger does not prevent this: both
transfers are individually affordable and are reserved as they start.

**Status:** fixed by this stage (§8).

### G2 — No trigger/retry dimension in attribution

Attribution counts operations and failures, but does not label interactive vs
background/scheduled, first attempt vs retry/fallback. A retry is simply another
operation. This limits a byte ranking by trigger; it does **not** hide bytes.

**Status:** identified, not implemented (B2/B3 scope; requires call-site
trigger knowledge and a documented decision, not a deployment blocker).

### G3 — Telegram upload retry accounting undercounts

`TelegramUploadTracker` adds positive deltas only and treats a restarted upload
(upload progress that goes backwards) as already accounted. Telethon restarts
its cumulative `pos` at 0 for a new `upload_file` call, so a genuine retry is a
real re-transmission that this counter omits. Result: a **lower bound**, never
an overcount.

**Status:** identified, not implemented in this stage (measurement-only change
with its own semantics tests; not a deployment blocker). It must not be read as
"retried uploads are free".

### G4 — HTTP transport failures are only partially marked

A response with status ≥ 400 marks the operation failed; an exception raised by
`httpx` without a response (connect error, timeout) is not observed by the
request/response hooks.

**Status:** identified, not implemented in this stage; `failed_operation_count`
is therefore a lower bound on HTTP failures.

### G5 — Paths that are not measured at all

Telegram MTProto control/framing, the helper bot, Storage request framing and
downloads, web responses served to clients, DNS/TLS/TCP and retransmissions.
These are the largest part of the historical residual and remain **UNKNOWN**.

## 8. Protection added by Egress Guard v1

A process-wide admission bound for LARGE governed uploads:

- large = declared payload ≥ 8 MiB (`LARGE_TRANSFER_MIN_BYTES`);
- at most 1 in flight (`MAX_CONCURRENT_LARGE_TRANSFERS`);
- no waiting, no queueing, no background task: a second large transfer is
  refused immediately with `OutboundTransferBusyError`
  (`large_transfer_already_in_flight`), a bounded policy-class error that the
  existing callers already handle as an honest refusal;
- the slot is held across the reservation **and** the upload RPC and released
  on success, refusal, failure and cancellation (`large_transfer_slot`);
- the slot has no time-based expiry: it is owned by its transfer until that
  transfer exits, because a timer cannot distinguish a crashed transfer from a
  slow one and would admit a second large transfer while the first still sends;
- small and text payloads never take a slot, so ordinary interactive use is
  unaffected;
- wired at the three verified large upload seams: Deep Save single, Deep Save
  album member, and file-name re-upload.

Recovery is automatic: the next transfer is admitted as soon as the slot is
released by the transfer that owns it.

## 9. Egress attribution — what is measured, what is not

Enablement: `RENDER_EGRESS_ATTRIBUTION=1` (exactly `"1"`). Process-local
counters, reset on restart; one aggregate line per category/label at most every
300 s, one bounded idle status per hour, flush on shutdown.

| Dimension | Status |
|---|---|
| Outbound HTTP request-body bytes | **MEASURED** as the declared `Content-Length` of the prepared request (not wire bytes, not headers) |
| Inbound response-body bytes | **MEASURED** as the stream is consumed; a closed stream records only consumed bytes |
| Telegram file upload bytes | **MEASURED** as acknowledged cumulative progress (lower bound; see G3) |
| Telegram download bytes | **MEASURED** as file size, recorded as **inbound**, not egress |
| Operation / failure / unmeasured counts | **MEASURED** per category/label |
| Month-to-date totals | **MEASURED** in-process, lost on restart |
| Render platform aggregate | **MEASURED** externally (when the API key is set), with missing hours reported, never zero-filled |
| Unattributed residual | **ESTIMATED** as `render_month − measured_month` in the totals line; its composition is **UNKNOWN** |
| Transport/framing overhead | **NOT MEASURED**; the estimate channel exists but is deliberately unused (no defensible per-request factor) |
| MTProto/helper/web responses | **NOT MEASURED** |

Every totals line carries
`note=application_payload_only_not_render_bandwidth`. No line is allowed to
imply that application bodies are complete wire egress.

### 9.1 Evidence carried forward from B1 (labels preserved)

| Statement | Label |
|---|---|
| Recorded window: NAT ≈99.8 % and HTTP serving ≈0.2 % of platform points | MEASURED (historical, recorded at `0ae8434`, not re-measured) |
| Measured application request bodies ≈7–9 KB per 5 min (≈1.4 % of the platform total if sustained) | MEASURED (historical) |
| ≥≈98.6 % of the platform total is not explained by measured application bodies; the decomposition is UNKNOWN | ESTIMATED (residual by subtraction) |
| Per-message `list_event_tasks` GET scales one-for-one with new message events | VERIFIED path; volume UNKNOWN |
| Telegram media upload has the highest per-operation egress ceiling | VERIFIED bound; volume UNKNOWN |
| AI requests carry the tool contract twice and re-send it per round/retry | VERIFIED duplication; byte size UNKNOWN |
| No counter distinguishes interactive/background, retry/fallback | VERIFIED omission (G2) |

**No subsystem is ranked as the largest outbound-byte consumer**, because no
measurement supports that conclusion.

## 10. Deployment readiness

| Item | Finding |
|---|---|
| Render API key (`RENDER_API_KEY`) | **Required for media features.** The monthly measurement cannot be `trusted` without it, so the fail-closed policy refuses non-text outbound actions. `RENDER_SERVICE_ID` is injected by Render. |
| `RENDER_EGRESS_ATTRIBUTION=1` | Optional; enables the bounded attribution lines. No request is made by the counters themselves. |
| `RENDER_BANDWIDTH_SOURCES_DIAGNOSTIC=1` | Optional forensic diagnostic; one bounded request at startup and every 6 h, response capped at 512 KiB, timeout bounded, failures swallowed. It creates insignificant egress and cannot destabilize startup. |
| Free-plan constraints | No new dependency, service, database table or background task. The governor is already active; the only new state is an in-process slot table. |
| Blockers | None for code. The owner must set `RENDER_API_KEY` or accept that non-text outbound actions are refused by design. |

## 11. Unknowns

1. What actually composes the NAT residual (MTProto? PostgREST headers/framing?
   unhooked paths?). **UNKNOWN.**
2. The production month-to-date usage and whether the 4 GB target is currently
   approached before Render's own billing month. **UNKNOWN.**
3. Whether the owner has set `RENDER_API_KEY` in Render. **UNKNOWN.**
4. Whether historical NAT/HTTP proportions still hold. **UNKNOWN.**
5. The real byte impact of the concurrency bound. **NOT MEASURED** (it is a
   risk bound, not a claim of savings).

## 12. Explicit statements

- This stage changed only the governor (the large-transfer bound), three upload
  call sites, tests, and the three canonical documents.
- The superseded local correctness work for the attribution tracker (G3/G4
  fixes) was preserved in a git stash and **not** mixed into this delivery.
- No SQL ran, no Supabase schema/row was touched, no Render environment variable
  was changed, nothing was deployed, and no live traffic was generated.
- No bandwidth saving is claimed. No NAT composition was identified.
- The Self-Bot is not guaranteed to remain online; the objective is to reduce
  avoidable risk and keep protection/attribution running while investigation
  continues.
