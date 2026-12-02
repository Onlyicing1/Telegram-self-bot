# INVESTIGATION — Render bandwidth usage, the accounting gap, and the Bandwidth panel

**Date:** 2026-12-01

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), `main`

**Base commits:** examined at `f43de9cce1b0f62e9b859fb29536b5359ddbcc50`; integrated
with `origin/main` `7992d8bbd6366ffa5b81ea703ea4b9c56da80b0d` (the emergency egress
containment delivery) before this change was committed

**Scope:** a read-only review of the deployed code paths, counters and panels,
plus the smallest panel fix/redesign that the evidence supports. No Render API,
Supabase project, Telegram account, AI provider or web endpoint was contacted
from this workspace, and no deployment was made. Nothing below is inferred
from timestamps alone.

**Evidence labels:** **VERIFIED** = read directly from the source at the base
commit or measured locally. **SUPPLIED** = a figure the owner reported (the
~500 MB in under 24 hours). **UNKNOWN** = not establishable from this
workspace, with the exact missing evidence named.

---

## 1. Executive summary

1. **The Governor is not a network meter, so a large Render/Governor gap is the
   expected shape, not by itself evidence of a leak.** It is an admission
   ledger for *governed uploads*: it records the payload bytes it admitted for a
   fixed set of upload seams. Render's `bandwidth` metric is the platform's
   total egress for the service, including every byte the Governor never sees.
   **VERIFIED.**

2. **Render's only breakdown is a traffic class.** `/v1/metrics/bandwidth-sources`
   labels each point with `trafficSource ∈ {total, http, websocket, nat,
   privatelink}`. There is no destination, host, connection, endpoint or
   per-subsystem label. Render therefore cannot say which subsystem produced a
   byte, and this repository cannot recover that from platform data.
   **VERIFIED.**

3. **Two independent in-process meters exist, both opt-in and OFF by default.**
   `RENDER_EGRESS_ATTRIBUTION=1` enables framed-MTProto transport counters and
   HTTP body counters; `RENDER_BANDWIDTH_SOURCES_DIAGNOSTIC=1` logs Render's
   traffic-class split. With both disabled, a deployment can show a large Render
   total with no in-app attribution at all. **VERIFIED.**

4. **The ~500 MB figure is not explained by this review, and is not claimed to
   be.** Without the live traffic-class split (or the opt-in counters enabled on
   the running service) the bytes cannot be assigned to HTTP responses vs
   service-initiated traffic, let alone to one feature. The exact missing
   evidence is named in §5. **UNKNOWN.**

5. **Every candidate family is source-verified as an ungoverned or partially
   governed egress path**, and the panel now displays each separately instead of
   implying one total. The largest are: FastAPI responses (dashboard polling,
   SPA/guide assets, appearance image renditions), Telegram MTProto traffic
   (media uploads, panel sends/edits, keepalives), and provider/Supabase HTTP
   request bodies. **VERIFIED for the coverage gaps; UNKNOWN for their actual
   share.**

6. **The panel failure was a real rendering defect, and it is fixed.** An
   eligible main page (Settings is eligible) can be delivered as a PHOTO inline
   result whose text is its caption. Navigating from Settings into a child panel
   edits that same message; the old single-view Bandwidth text exceeded
   Telegram's 1024-character caption ceiling, so the edit failed with
   "caption too long". **VERIFIED.**

7. **An emergency containment layer now exists** (`backend/services/egress_emergency.py`,
   merged from `origin/main`). The panel reports its real state read-only in the
   Emergency Egress category; this investigation did not change it. **VERIFIED.**

---

## 2. What each source measures (VERIFIED)

| Source | Boundary | Period | Scope |
|---|---|---|---|
| Render `/v1/metrics/bandwidth` | All service egress the platform classifies | Hourly points, current UTC month (query clamped to 29 days) | Per Render service |
| Render `/v1/metrics/bandwidth-sources` | `total` and its `http`/`websocket`/`nat`/`privatelink` classes | Hourly points | Per Render service |
| Governor (`outbound_bandwidth_service`) | Upload payload it **admitted** through the guarded seams | UTC day / UTC month | Process + durable state |
| Emergency containment (`egress_emergency`) | Governed transfer admission: mode, single-transfer and daily caps, concurrency, refusals | Restart-loaded config; process counters since restart | Per process |
| Egress attribution (`observability/egress_attribution.py`) | Framed MTProto bytes per Telethon connection; HTTP request/response bodies | Process window + UTC month | Process memory, reset on restart |
| FastAPI responses | Nothing on the application side | — | — |
| Inbound traffic | Downloaded media and HTTP response bodies are recorded as **inbound** | — | Never egress; free on Render |

Consequences that matter for reconciliation:

* **Governor ≠ Render.** The Governor sees only payloads that pass its admission
  path; panel edits, update reception, keepalives, HTTP responses, provider
  request bodies and every small ungoverned action are outside it.
* **Transport ≠ payload.** `telegram_self_transport` counts framed bytes handed
  to the connection codec; `telegram_self_upload` (media) is a labelled *subset*
  of that. The two are reported separately and never summed.
* **Payload ≠ wire.** Transport excludes the TCPFull length prefix, TLS, TCP/IP
  headers, DNS and retransmissions, so it is a lower bound on `nat`.
* **HTTP response bodies served by this service are not attributed.** The HTTP
  hooks measure outbound *request* bodies from `httpx` clients and inbound
  response bodies they consume. Nothing counts bytes FastAPI writes to a
  browser, to Telegram's web-document fetcher, or to the guide/SPA routes.
* **Periods are not identical.** Governor periods are UTC calendar day/month;
  Render's monthly query starts at the month start but is clamped to 29 days and
  its latest hourly point typically lags about an hour. A same-day difference is
  indicative, not final.
* **Counters are process-scoped.** A restart resets the attribution window and
  month counters; the Governor's ledger survives a restart.

---

## 3. Where ungoverned egress can come from (VERIFIED code paths)

| Path | Why it can be material | Governed? |
|---|---|---|
| Dashboard/API responses (`backend/web/app.py`, `src/App.tsx`) | The dashboard polls `/api/saves`, `/api/bio`, `/api/logs` every 30 s; responses use `select("*")`, no compression middleware exists, and the API has no authentication. A left-open tab is a steady stream; a reload pulls the SPA bundle. | **No** |
| Appearance image renditions (`/appearance/image/...`) | An eligible main page with a preview is delivered as an inline PHOTO whose web document Telegram fetches from Render; the rendition can be up to the 5 MB Telegram photo cap. Every new panel message can trigger a fetch. | **No** |
| Telegram media uploads (Deep Save, albums, bulk send, renames, AI attachments) | The full media payload is uploaded to Telegram. Albums multiply by member count. | **Yes** (Governor + the emergency containment gate) |
| Other MTProto traffic (panel sends/edits, callback answers, keepalives, profile updates, updates) | Small per operation, persistent while panels are open or the profile scheduler runs. | **No** |
| Supabase and AI/STT/TTS HTTP requests | Request bodies (prompts, metadata, audio) and multipart framing; provider fan-out and retries multiply them. | Partly (media seams only) |
| Render metrics calls | One metrics request per policy refresh (5-minute cache) and the opt-in source diagnostic (≤ every 6 h). | **No** (small) |

No code path was found in this review that uploads media outside
`save_service`, `retrieve_service`, `telegram_api/media.py` and the AI delivery
tool, and no retry loop was found that re-sends a payload on its own. That is a
statement about the code, not a measurement of the running service.

---

## 4. What the ~500 MB in under 24 hours is consistent with (SUPPLIED arithmetic)

* 500 MB in one UTC day is ≈3.3× the Governor's 150 MB daily cap and ≈12.5% of
  its 4 GB monthly cap. A day at that level is compatible with ungoverned
  classes alone (HTTP responses, appearance images, provider/Supabase bodies)
  *or* with governed media uploads *or* both.
* A single album at the default 50 MB member limit can be ~500 MB. A single
  dashboard tab polling 50-row `select("*")` responses every 30 s is thousands
  of requests per day; the guide/SPA bundle is a few hundred KB per reload.
* These are order-of-magnitude statements from verified limits, **not**
  attribution. They do not establish which class produced the observed bytes.

## 5. The exact missing evidence

To attribute the 500 MB, one of these is required:

1. **Render's traffic-class split for the same window** — the Network Metrics
   graph (HTTP Responses vs Service-Initiated) or
   `/v1/metrics/bandwidth-sources`. This separates `http` (responses served by
   this service, including the dashboard and appearance renditions) from `nat`
   (service-initiated traffic). Enabling
   `RENDER_BANDWIDTH_SOURCES_DIAGNOSTIC=1` makes the service log this split at
   startup and at most every six hours; the panel then shows it read-only.
2. **The opt-in in-process counters** (`RENDER_EGRESS_ATTRIBUTION=1`) for a full
   UTC month, to compare framed transport bytes and HTTP request bodies against
   the platform total. The residual is the part neither seam measures.
3. Per-response byte logging or an access log with sizes if the split shows
   `http`; per-transfer reservation logs if it shows `nat`.

Without (1) or (2), any single-source explanation would be speculation. This
report therefore does not claim the discrepancy is resolved.

---

## 6. The panel rendering failure (root cause and fix)

**Failure:** `EditInlineBotMessageRequest` rejected the Bandwidth panel with
"caption too long".

**Mechanism (VERIFIED):** `appearance_service.apply_to_inline_results` rebuilds
an eligible main page's inline result as a `type="photo"` result whose
`send_message` is `InputBotInlineMessageMediaAuto`, i.e. the panel text becomes
a media **caption**. `PAGE_DEFAULTS` includes `settings`, and the Bandwidth panel
is a Settings child. Clicking it edits the same message through
`panels._safe_edit` → `event.edit(...)`; on a media message Telegram caps the
text at `MAX_CAPTION_CHARS = 1024`. The previous single-view Bandwidth body
carried both sources plus notes and a refresh notice; measured locally at 900
characters for a compact case and longer with unavailable details and notices,
so it can cross 1024. The failure is a caption-limit defect, not a data defect.

**Fix, at the cause:**

* The Bandwidth panel now composes every view under `CAPTION_SAFE_CHARS = 900`
  (including its title). Category bodies are small by design; a hard composer
  bounds them anyway and appends an explicit "trimmed to fit Telegram's caption
  limit" marker instead of dropping content silently.
* `_safe_edit` additionally detects a caption-too-long rejection, retries the
  same edit once with the text bounded to Telegram's caption ceiling (cut at a
  line boundary, with the same visible marker) and logs the trim. No panel can
  lose its paint to this error any more, and the untrimmed content is never
  discarded without saying so.

---

## 7. The category UI (VERIFIED behaviour)

* The Bandwidth view shows a compact overview (Render total, Governor total,
  their same-month difference when calculable, period, freshness, attribution
  state) and **one button per category**. Nothing is expanded by default.
* Categories, all backed by existing data: Render Usage, Telegram Self Traffic,
  Helper Traffic, HTTP Traffic, Governor Accounting, Egress Containment, Daily
  Statistics, Monthly Statistics, Diagnostics.
* Clicking a category opens only that category on the same message
  (`bandwidth_view` child panel, category key in the callback's `extra`). Back
  returns to the category list; Home/Close are the shared navigation rows.
* Refresh re-reads only the selected view; it never expands another category.
* An unknown/stale category key falls back to the overview with an explicit
  notice; owner authorization and the single callback router are unchanged.
* **Emergency Egress** reads `egress_emergency.get_status()` (read-only): mode,
  single-transfer limit, active/peak concurrency, in-flight bytes, the daily
  governed cap when configured, whether new governed transfers are currently
  allowed or refused and why, admissions/refusals since restart, and whether the
  accounting it evaluates is trusted. A misconfiguration is shown as
  "governed transfers are refused" with its reason, never as a normal state.

---

## 8. Validation

* `tests/test_bandwidth_panel.py` (18 tests) and
  `tests/test_render_bandwidth_panel.py` (3 tests): overview composition under
  the caption ceiling, every category's composed text under the ceiling, all
  categories collapsed, one-at-a-time opening, Back, Refresh, owner rejection,
  stale keys, missing metrics, media/transport separation, HTTP aggregation,
  policy display, containment wording, traffic-source display, caption retry.
* Related suites (`test_bandwidth_panel`, `test_render_bandwidth_panel`,
  `test_egress_attribution`, `test_egress_nat_attribution`,
  `test_egress_emergency`, `test_render_bandwidth_service`,
  `test_render_bandwidth_sources_diagnostic`, `test_outbound_bandwidth_governor`,
  `test_outbound_bandwidth_policy`, `test_outbound_transfer_concurrency`,
  `test_outbound_upload_governance`): **318 passed, 2 failed** — both
  pre-existing and environment/date dependent (see §9).
* Full suite: **8,316 passed, 27 skipped, 6 failed** — the same six failures the
  repository already had before this task.
* `compileall` and `git diff --check`: clean.

## 9. Limitations

* No live Render/Supabase/Telegram/provider data was read; the ~500 MB figure
  remains unattributed.
* Two failures are pre-existing test-environment artifacts, not regressions:
  `test_render_bandwidth_sources_diagnostic::test_maybe_run_is_bounded_to_six_hours`
  assumes `time.monotonic()` is larger than the six-hour interval (it is ~794 s
  in this fresh VM), and
  `test_outbound_bandwidth_policy::test_utc_month_rollover_ignores_the_previous_month_floor`
  hard-codes a following month that is now the current month.
* `test_database_architecture_doc`, `test_database_setup_order`,
  `test_private_message_db_security` and the `test_task_scheduler` recovery test
  were already failing at the base commit (documented repository state, not this
  change).
* The emergency containment layer's own investigation and policy record is
  preserved as Part 2 below; it was delivered before this panel work.

---

# Part 2 — Emergency egress containment (prior investigation, preserved)

# Emergency Egress Containment — Investigation and Policy Record

**Investigation date:** 2026-12-01
**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS Telegram self-bot)
**Branch:** `main`
**Base commit examined:** `5fa81c366678b622fa2e22c9f1f9f9687af778bb`
**Implementation commit:** recorded in `IMPLEMENTATION_REPORT.md` §9
**Status:** Emergency containment implemented, tested offline and documented. No
deployment was performed. No bandwidth reduction is claimed.

**Evidence labels**

| Label | Meaning |
|---|---|
| **VERIFIED** | Established directly from the current source, tests or configuration at the examined commit. |
| **REPORTED** | A production observation supplied with the task or recorded by an earlier investigation; not re-measured here. |
| **ESTIMATED** | Arithmetic from verified or reported values, with the method shown. |
| **UNKNOWN** | Cannot be established from the available evidence. |

---

## 1. Why an emergency layer exists

The deployed Self Bot's Render outbound bandwidth is rising faster than the
project can attribute it. The task supplied these observations:

- Render classifies nearly all outbound bandwidth as Service-Initiated/NAT.
- The latest dashboard snapshot showed approximately **143 MB** of monthly
  usage (**REPORTED**, not re-measured by this task).
- Application-level attribution is deployed, but a substantial part of
  Render's bandwidth remains unexplained.
- Telegram Self MTProto is a significant measured contributor.
- HTTP body traffic is measurable and can spike.
- Large Telegram media transfers can produce multi-megabyte bursts.

Waiting for a full month of attribution before acting was explicitly rejected.
This stage therefore adds a **conservative, reversible, configuration-only
admission layer** on top of the existing governor. It reduces the blast radius
of the controllable, high-cost payload paths without touching Telegram
connectivity, update reception, the runtime supervisor, scheduling cadence or
any essential control traffic.

The layer is containment, not optimization. It does not establish which
subsystem consumes the most bandwidth, and it does not claim to solve the
bandwidth problem.

---

## 2. Scope and explicit non-goals

### In scope

- Inspect the deployed transfer paths and the existing governor/policy.
- Add admission for large or potentially expensive payload transfers.
- Add an explicitly named, reversible emergency mode.
- Reuse the existing ledger, reservations, hard limit and staged policy.
- Expose bounded status through the existing Bandwidth Usage panel.
- Add focused tests and document limits, defaults and remaining risk.

### Not done (explicitly prohibited or out of scope)

- No change to Telegram update reception, connection lifecycle, reconnect,
  keepalive, heartbeat cadence or `RuntimeSupervisor`.
- No second scheduler, executor, Telegram client, quota engine or accounting
  ledger.
- No change to `Taskloom`/scheduler polling cadence or task semantics.
- No disabling of AI, media, automation, the helper bot or database features.
- No Supabase schema change, SQL execution or migration.
- No change to the existing daily/monthly limits, staged tiers or 4 GB hard
  limit.
- No modification of `DATABASE_ARCHITECTURE.md`.
- No deployment to Render.
- No live traffic experiment and no fresh production measurement.

---

## 3. Current limits and governor behavior (VERIFIED)

`backend/services/outbound_bandwidth_service.py` is the single accounting and
policy authority.

| Item | Value | Behavior |
|---|---|---|
| Daily ledger limit | `150_000_000` bytes | A reservation above it raises `OutboundBandwidthExceededError(period="daily")`. |
| Monthly ledger limit | `4_000_000_000` bytes | Same, `period="monthly"`. |
| Monthly hard limit | `4_000_000_000` bytes (`MONTHLY_HARD_LIMIT_BYTES`) | Independent stop; reached or crossed by a proposed reservation refuses governed non-text payloads. |
| Staged policy | 50 / 60 / 70 / 80 / 90 % at 2.0 / 2.4 / 2.8 / 3.2 / 3.6 GB | Cumulative action-class restrictions (automatic media → bulk → provider media → uploads → text-only). |
| Text exemption | ≤ 32 KiB explicitly accounted | Larger "text" payloads are treated as unknown media. |
| Persistence | `panel_settings.outbound_bandwidth_state` JSONB | Reservations survive restart; no separate RAM ledger. |
| Serialization | Process-wide `threading.Lock` | Read → check → write → confirm inside one process; **not** a distributed lock. |
| Measurement | `max(Render month, governor month, persisted floor)` | Never summed, so a byte counted by both is not double-counted. |
| Trust | Render must be fresh (≤ 3 h), same UTC month, well-formed; governor state must be readable | Media is denied when the measurement is unavailable, untrusted or partial. |

The governor is fail-closed: no database, an unreadable/malformed row, a refused
or unconfirmed write, and an unavailable/untrusted measurement all deny the
payload rather than being read as zero.

### Existing admission points

An existing process-wide **large-transfer lease** (`large_transfer_slot`,
`MAX_CONCURRENT_LARGE_TRANSFERS = 1`, threshold `LARGE_TRANSFER_MIN_BYTES =
8 MiB`) is held by Deep Save and file-name rename around their reservation and
the transfer RPC. It bounds simultaneous large uploads. This stage REUSES that
lease and does not add a second slot table.

| Path | Existing protection before this stage |
|---|---|
| Deep Save (single) | Declared-size policy check before download; reservation before upload. |
| Deep Save (album) | Pre-flight per-member declared-size check and policy check; reservation per member before its upload. |
| Save by Link | Follows `execute_save`; same as above. |
| File-name rename (download → re-upload) | Policy check before download; reservation after download, before upload. |
| Voice note | Policy + reservation before upload. |
| AI result attachment | Policy + reservation before upload. |
| OCR / STT provider upload | Policy + reservation (including base64 expansion for Gemini); STT fallback re-reserves per attempt. |
| Appearance Storage upload | Reservation before upload. |
| Anti-edit Storage snapshot | Reservation before upload (path currently has no call site — see §7). |

---

## 4. Gaps the emergency layer closes (VERIFIED)

1. **No admission before download.** The existing lease bounds simultaneity at
   the upload boundary, but a large transfer could download first and only then
   discover that the lease was busy. Admission now consults the lease before a
   download, and holds that same lease for paths that do not acquire it at
   upload.
2. **No global per-transfer ceiling.** A single Deep Save could carry the
   configured `max_deep_save_mb` (default 50 MiB; DB-bounded 1–500 MiB), and an
   album up to 10 such members. The ledger bounded the month, not one transfer.
3. **No post-download size check for a single Deep Save.** `_deep_save_one`
   checked the *declared* `file_size` before download; a message that declared
   less than it carried could still be downloaded and then uploaded. (The album
   path already re-checked each member after download.)
4. **No pre-download check for rename.** The saved item was downloaded before
   its size was reconsidered; only the upload reservation bounded it.
5. **No stricter emergency daily sub-budget.** The daily ledger allows
   150,000,000 bytes; there was no way to hold governed transfers to a smaller
   daily figure during an incident.
6. **No single, named, reversible switch** that tightens all of the above
   without changing code.

The existing ledger already prevented *collective* budget overrun at the
reservation boundary; the gap was burst shape, transfer size and pre-download
behavior, not double spending.

---

## 5. Emergency containment design

`backend/services/egress_emergency.py` adds only admission decisions:

- a hard per-transfer size ceiling;
- a pre-download check of the existing large-transfer lease, and holding that
  same lease for paths that do not already acquire it (no second slot table);
- a stricter daily governed-payload cap evaluated against the **same persisted
  daily ledger**;
- deterministic refusal codes and a bounded status snapshot.

It never reserves, records or refunds bytes. Every transfer still calls
`reserve_outbound_bytes` exactly once immediately before transmission, so a
transfer is counted once.

### Admission order

1. Configuration must be valid; otherwise refuse (`emergency_invalid_configuration`).
2. The requested/declared size must fit the configured ceiling
   (`emergency_transfer_too_large`).
3. If a daily cap is configured or emergency mode is on, the existing ledger
   must be readable (`emergency_accounting_unavailable` otherwise — fail closed).
4. `daily_used + size` must fit the configured daily cap
   (`emergency_daily_transfer_budget`).
5. `monthly_used + size` must stay below the existing 4 GB hard limit
   (`emergency_monthly_egress_budget`).
6. For a large transfer (≥ 8 MiB), the existing one-at-a-time lease must be
   free (`emergency_concurrent_transfers`); denial is immediate, never queued.
   Paths that do not acquire the lease at upload hold it from admission; Deep
   Save and rename re-check it authoritatively at upload.

Admission reads only the local persisted ledger. It makes **no HTTP request**
and never calls the Render API.

### Fail-closed rules

- In emergency mode, unavailable accounting refuses the transfer before any
  download.
- In normal mode, unavailable accounting without a configured cap defers to the
  governor, whose reservation still fails closed before the payload leaves.
- A configured cap that cannot be evaluated (accounting unavailable) refuses;
  it is never treated as unlimited.
- Invalid configuration refuses all governed transfers rather than silently
  falling back to permissive defaults.
- A refusal does not leave the existing lease held: a lease acquired by
  admission is released when a later check refuses, and otherwise by the
  caller's `finally`.

### What remains unchanged

- The governor, its ledger, its limits, its tiers and its hard limit.
- The existing large-transfer lease: same one-at-a-time bound, same 8 MiB
  threshold, same acquisition/release semantics. Admission never loosens it and
  never creates a second lease.
- The staged policy snapshot and its five-minute refresh in the existing
  heartbeat (no new polling).
- Telegram connectivity, update loops, keepalive, reconnect and supervisor.
- The task scheduler and every polling cadence.
- Text messaging, AI text requests, PostgREST traffic and web endpoints.

---

## 6. Configuration and defaults

All variables are optional. A change requires a process restart/redeploy:
Render does not hot-reload environment variables into a running process.

| Variable | Default | Valid range | Meaning |
|---|---|---|---|
| `EGRESS_EMERGENCY_MODE` | off | `1/true/yes/on` or `0/false/no/off` | Enables emergency limits. Any other value is invalid and refuses transfers. |
| `EGRESS_EMERGENCY_MAX_TRANSFER_MB` | `10` | 1–500 | Per-transfer ceiling while emergency mode is on. |
| `EGRESS_EMERGENCY_DAILY_MB` | `64` | 1–150 | Daily governed-payload cap while emergency mode is on. |
| `EGRESS_TRANSFER_MAX_MB` | `0` (disabled) | 0–500 | Additional per-transfer ceiling in normal mode. |
| `EGRESS_TRANSFER_DAILY_MB` | `0` (disabled) | 0–150 | Additional daily governed-payload cap in normal mode. |

Concurrency is **not** a new configuration dimension. The existing lease fixes
one large transfer (≥ 8 MiB) in flight; this stage neither raises that bound nor
introduces a competing one.

`MB` in these names means MiB (1024 × 1024 bytes), matching
`max_deep_save_mb`. The existing governor limits are decimal bytes; the
effective cap is always the lower of the two, never a replacement.

When both normal and emergency ceilings are configured, the tighter one wins.

### Why these defaults

- **10 MiB per transfer:** below the 50 MiB Deep Save default and far below the
  500 MiB DB maximum; large enough for ordinary photos, voice notes and short
  documents. It does not change the configured `max_deep_save_mb`; it adds an
  independent ceiling.
- **One large transfer in flight:** inherited unchanged from the existing
  lease. It prevents a burst of simultaneous large uploads; the owner can retry
  after the active transfer finishes, and refusals are immediate and
  deterministic.
- **64 MiB/day:** 42.7 % of the existing 150,000,000-byte daily ledger. Even if
  sustained for a 31-day month it is ≈2.18 GB, leaving headroom below the 4 GB
  monthly hard limit for non-governed traffic. This is a ceiling, not an
  expected usage figure.

No new monthly quota is introduced. The existing 4 GB hard limit and the staged
policy remain authoritative.

---

## 7. Path coverage

### Protected by the new layer

Every row below also consults the existing lease before a large (≥ 8 MiB)
operation and holds that same lease where its upload path does not already
acquire it.

| Path | Admission point | Size signal | Reservation still applied |
|---|---|---|---|
| Deep Save (single) | `execute_save`, before `_deep_save_one` | Declared size; re-checked from real downloaded bytes before upload | Yes, before upload |
| Deep Save (album) | `execute_save`, before `_deep_save_album` | Sum of declared member sizes; each member re-checked after download | Yes, per member |
| Save by Link | Same `execute_save` pipeline | Same | Yes |
| File-name rename | Before download, from the saved row's `file_size`; actual size re-checked after download | Row metadata / real bytes | Yes |
| Voice note | Before upload | Real audio buffer | Yes |
| AI result attachment | Before upload | Real payload | Yes |
| OCR provider upload | Before recognition | Real image bytes | Yes (engine) |
| STT provider upload | Before recognition (one admission for the whole chunk/pass/fallback operation) | Real audio bytes | Yes (per engine attempt) |
| Appearance Storage upload | Before upload | Real object bytes | Yes |

### Not protected, by design or because there is no local payload

| Path | Why |
|---|---|
| Telegram update reception, RPCs, keepalive, reconnect | Essential connectivity; explicitly preserved. |
| Text messages, panel edits, callbacks, inline results | Small control payloads; restricting them would risk controllability. |
| PostgREST reads/writes, AI text requests, web responses | Not media transfers; request bodies are small and already bounded elsewhere. Response bytes are ingress, not outbound request-body egress. |
| Telegram forward/copy retrieval (`do_retrieve`) | Telegram performs the forward server-side; the bot uploads no media payload. Existing staged policy still applies. |
| Helper bot panels | Text/inline results only; no media upload path in the helper. |
| Anti-edit Storage snapshot | Its function currently has **no call site**; its existing reservation remains if it is ever wired. |
| Single Deep Save in normal mode, declared size wrong | Normal mode has no containment ceiling, so only the existing `max_deep_save_mb` declared-size check applies. This is unchanged behavior; emergency mode closes it. |
| MTProto/NAT traffic, TLS/TCP overhead, un-hooked HTTP | The application cannot selectively throttle these without altering connectivity. Their composition remains **UNKNOWN**. |
| Web response bodies | Served to clients; not an outbound *request* payload and not part of this admission layer. |

---

## 8. Essential traffic deliberately preserved

- `RuntimeSupervisor`, `client.run_until_disconnected()`, reconnect/rebuild and
  the recovery lock.
- Telegram update handlers, `NewMessage` dispatch, callback gate and panel
  lifecycle.
- Heartbeat (30 s), keepalive (existing cadence), failsafe and profile scheduler.
- Task scheduler cadence, occurrence claiming, Taskloom execution and answers.
- Helper bot lifecycle and inline control panels.
- Text commands (`Menu`) and AI text requests.
- Database/PostgREST behavior and the read-only dashboard API.

The containment layer is invoked only by payload-transfer operations. It cannot
deny an update, a callback, a heartbeat, a scheduler wake or a text response.

---

## 9. Measurement trust and limits

- Admission reads the **governor ledger**, which counts only governed
  application payloads that call `reserve_outbound_bytes`. It is not a
  measurement of Render's total egress.
- Render's platform metric remains the only aggregate source. Its
  `trafficSource` semantics (`nat` vs `http`) are **UNKNOWN** in this
  repository. The historical observation (NAT ≈ 99.8 % of reported points,
  HTTP ≈ 0.2 %) is **REPORTED**, not re-measured here.
- The existing staged policy still requires a trusted Render observation for
  media at runtime; admission does not replace or relax that check.
- A limited ledger can be below the platform total while still being accurate
  for what it counts. Admission decisions are therefore conservative for
  governed payloads, not proof about the remaining platform traffic.
- No fresh production measurement, API call or live experiment was performed.

---

## 10. Counters, restart and refusal behavior

- The active large-transfer count comes from the existing governor lease.
  Admission counters (`admitted`, `refused`, per-reason counts, in-flight
  bytes) are **process-local** and reset on restart/redeploy.
- The persisted ledger is unchanged and survives restart. Reservations are never
  refunded by this layer.
- Slots are released in `finally`, including cancellation and exceptions;
  release is idempotent and cannot make the active count negative.
- A denied transfer returns a deterministic reason code and a bounded sentence.
  Deep Save/rename/voice/attachment/OCR/STT surface it through their existing
  error channel; a Storage upload raises and is not performed.
- The Bandwidth Usage panel shows: mode, effective transfer ceiling, concurrent
  active/max/peak, accounting trust, daily governed cap and remaining (when
  configured and trusted), whether new transfers are allowed, the current
  refusal reason, and process totals since restart.
- Refusal logs are one bounded `WARNING` line with reason, internal label and
  byte counts. They contain no message content, file names, chat ids,
  credentials or session data.

---

## 11. Remaining risks

1. **NAT/MTProto dominance is not addressed.** The layer cannot reduce
   connection, keepalive or protocol traffic without risking connectivity.
2. **The configured ceilings are policy, not measured optima.** 10 MiB and
   64 MiB/day are conservative choices; real workload data may justify
   different values.
3. **Normal-mode Deep Save still trusts the declared size** for its
   `max_deep_save_mb` check. Emergency mode adds an actual-size check, but
   normal mode does not. Raising this as a separate change requires evidence.
4. **Provider request bodies can exceed the raw input ceiling** after base64
   encoding (Gemini). Admission caps the raw payload; the reservation counts
   the expanded payload. The two are intentionally separate and documented.
5. **The ledger and the large-transfer lease are process-serialized, not
   distributed.** A multi-instance deployment would not share them. The project
   deploys one runtime.
6. **Configuration errors refuse transfers** until corrected and restarted. That
   is deliberate fail-closed behavior, but it is an operational footgun if a
   typo is deployed.
7. **Small transfers can still be frequent.** The daily cap bounds total
   transfer volume, not request frequency.
8. **No savings are claimed.** The effect on Render's monthly number is unknown
   until production data is compared.

---

## 12. Test evidence

- New focused tests: `tests/test_egress_emergency.py` (36 tests) — mode parsing,
  invalid configuration, size ceilings, concurrency, concurrent daily-cap
  admission, actual-size re-check and growth, unavailable accounting, no
  reservation double-count, no Render call, status/refusal reporting,
  exception-safe release, and a pre-download Deep Save refusal.
- Merged focused suites (new + transfer-concurrency + save/rename/album/panel):
  **208 passed**.
- Media/voice/appearance suites: **587 passed**.
- Full suite (excluding the unrelated pre-existing untracked test file):
  **8,319 passed, 6 failed, 27 skipped**. All six failures were reproduced on the
  base commit `5fa81c3` and are pre-existing; none is caused by this change.
  The exact list is in `IMPLEMENTATION_REPORT.md` §8.

---

## 13. Next action

1. Deploy with emergency mode enabled and the documented defaults, then observe
   the existing Bandwidth Usage panel and Render's metric.
2. Keep `RENDER_EGRESS_ATTRIBUTION=1` enabled for a bounded observation window
   and reconcile the ledger against Render's aggregate.
3. Use that evidence before changing any default, adding a new limit, or
   claiming a bandwidth reduction.
4. Do not treat this containment as B4 optimization: B3 (baseline/hotspots) and
   B5 (measured validation) are still required.

---

# Part 3 — Optional traffic control audit (VERIFIED)

**Date:** 2026-12-01. Read-only audit of the current source plus the control
layer implemented on top of it. No external request was made.

## 1. What is genuinely optional and switchable

| Path | Classification | Decision |
|---|---|---|
| Render `/v1/metrics/bandwidth` read issued by the Bandwidth panel (`bandwidth.py::_render_usage`) | Optional, on demand | Gated; OFF by default |
| Render `/v1/metrics/bandwidth-sources` reads (startup + 6-hourly from the heartbeat) | Optional, background | Gated; OFF by default, still requires `RENDER_BANDWIDTH_SOURCES_DIAGNOSTIC=1` |
| `/api/saves`, `/api/bio`, `/api/logs` reads used by dashboard polling | Optional, repeated | Gated; OFF returns a bounded `disabled` payload with no database read |
| `/api/ai/models`, `/api/ai/models/{provider}`, `/api/ai/test-models` | Optional, provider HTTP | Gated; OFF returns 503 before any request |
| Appearance image renditions (`/appearance/image`, inline photo panels) | Optional, image bytes | Owned by the existing `appearance_preview_enabled` switch (OFF by default); exposed read-only in the emergency panel |

## 2. What is deliberately NOT switchable, and why

* **The governor's Render policy read** (`refresh_policy_snapshot`). It is part
  of the admission decision chain: gating it would make every governed upload
  fail closed, which breaks the runtime instead of containing optional traffic.
* **Telegram sessions, keepalive, heartbeat, failsafe, RuntimeSupervisor, the
  dispatcher.** Their traffic is the condition for the bot existing at all.
* **Governor ledger/hard limits and `egress_emergency`.** These are the safety
  boundary the containment layer must not weaken.
* **Owner-initiated AI/provider calls and Save transfers.** These are explicit
  owner actions, not optional background traffic; refusing them silently would
  change product behaviour rather than contain egress.
* **`/health` and the SPA/static assets.** Render's health check and the
  dashboard's own files must keep being served.

## 3. Persistence and fail-closed behaviour (VERIFIED)

One bounded JSON document in the existing `bot_settings` store, key
`optional_traffic_controls`: `{"version":1,"enabled":{...}}`. Only known
control keys with a literal JSON `true` count as enabled. Missing document,
unreadable store, invalid JSON, wrong types and unknown keys all resolve to
OFF. The cache is loaded at startup (main + supervisor) and written through on
toggle; a failed write leaves the previous (OFF) state in place.

## 4. Honest limits

Disabling these paths removes a bounded number of small requests; it does not
identify or explain the reported ~500 MB. Because the controls are OFF by
default after this change, the first measurement window after a deploy will
show a *different* traffic shape than the historical window, so a comparison
must account for that.

---

# Part 4 — Idle Render bandwidth investigation (2026-12-02, PARTIAL)

Read-only source investigation plus bounded instrumentation. No live Render,
Telegram or Supabase request was made from this session, and no production
setting was changed.

## 1. What is confirmed

### 1.1 The Supabase counter semantics

`backend/db/transport.py` builds the one PostgREST session with
`egress.sync_client_kwargs("supabase_rest", "postgrest")`. Those hooks are the
only place a Supabase request is recorded:

* `_on_request` runs once per HTTP request that httpx emits and calls
  `record_exact(category, body_length, operations=1)`. `operation_count`
  therefore counts **HTTP requests**, not response-body reads, not a
  table/row, and not a retry. httpx performs no automatic retry here.
* `_on_response` records the consumed response bytes through
  `record_inbound`, i.e. `inbound_operation_count`/`exact_inbound_bytes`, and
  `mark_failed` for HTTP >= 400. Inbound bytes are never added to outbound.
* The request body is `Content-Length` (0 for a body-less GET, `None` =
  unmeasured for a chunked body). Headers, TLS, TCP, DNS and Retransmits are
  **not** measured.

Focused tests already pin this: one request = one operation, a 500 KB response
is not outbound, and a streamed body is reported unmeasured.

### 1.2 The one unconditional per-message Supabase request

`backend/bot/router.py` registers `backend/bot/handlers/task_events.py` on
`events.NewMessage()`. For every new message the handler:

1. runs `private_message.enforce_incoming`, whose strict private-user
   identity prefilter performs **no I/O** for channels, groups and outgoing
   messages (`backend/bot/handlers/private_message.py`);
2. offers the message to `TaskAnswerResolver`, which reads the repository
   **only when the event is an owner reply** to a known question
   (`reply_to_message_id` is a positive int);
3. always offers it to `TaskEventDispatcher.handle_event`, which calls
   `repository.list_event_tasks(owner_id, 20)` **before** checking whether
   any event task exists (`backend/ai/task_event_dispatcher.py:164`).

The query is one PostgREST request:
`ai_tasks select * where owner_id and status='active' and
schedule_type='event' order id limit 20` (`task_repository.py:1280`).

The other NewMessage handlers do not add a per-message Supabase request:

* `anti_edit_delete` loads its configuration once (a failed load is gated by a
  5-second retry floor) and its `enabled` default is **False**; only enabled
  private chats are archived (`anti_edit_delete_service.py`);
* `ghost_seen_v2`, `history`, `evidence` and `todo` register no
  `NewMessage` handler; `misc`/`ai_unified`/reactions/emoji replacement
  handle outgoing messages only.

### 1.3 The scheduler and the background loops are too slow to explain 1,327–2,469 requests / 5 min

`TaskScheduler.run_once` performs at most three small reads per wake
(`list_due_retry_occurrences`, `list_due_tasks`, `next_run_hint`) and the
wake sleeps up to `WAKE_INTERVAL_SECONDS = 60`; the normal rate is therefore
~3 requests/minute (15 per 5-minute window), not thousands. The Render policy
read is cached for 300 s and the sources diagnostic runs every 6 h. The
60-second `ASYNC_TASK_DUMP` is stdout logging only — it makes no Supabase or
Telegram request.

### 1.4 Application payload cannot equal Render's metric

The quoted five-minute windows carry 5.0–7.1 KB outbound and 13.1–17.0 KB
inbound application payload across 1,327–2,469 requests. That is roughly
1.4–2 MB/day of payload, while Render reports 7–41 MB/hour. The two numbers
are not the same measurement and the payload sum is not expected to match
Render's NAT metric.

The missing part is per-request HTTP/TLS/TCP framing. At 4.4–8.2 requests/s,
even ~0.9–2 KB of request+response headers/TLS/TCP per request is 14–59
MB/hour. **Request rate, not body size, is therefore the dominant factor**;
this arithmetic is confirmed, but which requests carry it is not yet attributable
from the old counters.

## 2. High-confidence suspects and remaining uncertainty

1. **The per-message `list_event_tasks` query.** It is the only unconditional
   Supabase request on the incoming-message path, and it runs even when no event
   task exists. Its rate equals the incoming `NewMessage` rate. If the owner's
   account is in many channels/groups, 4.4–8.2 messages/s is possible; the
   old logs do not measure that rate, so this is high confidence, not proof.
2. **Telegram MTProto updates** (channel posts, edits, reads, presence) are a
   second unmeasured traffic class. Framed MTProto bytes are counted only when
   `RENDER_EGRESS_ATTRIBUTION=1` and only for the transport wrapper; the
   quoted Supabase counters say nothing about Telegram bytes.
3. **HTTP/1.1 framing overhead of the small requests.** The payload counters
   exclude headers/TLS/TCP; at this request rate that overhead can exceed the
   bodies by an order of magnitude.
4. **Residual:** a second Supabase caller (e.g. a browser dashboard read), a
   retry/teardown path, or a helper-client transport. Before this change
   every Supabase request carried the same `postgrest` label, so the source
   could not be separated.

## 3. Instrumentation gaps found

* Supabase operations had **one label** (`postgrest`) for every call site, so
  the existing counters could not say whether the volume was the task event
  query, a scheduler poll, or a dashboard read.
* No Telegram update counts by constructor/type and no new-message count.
* No HTTP method count, so body-less GETs and writes could not be separated.
* No application measurement of HTTP headers/TLS/TCP; the MTProto transport
  wrapper measures framed MTProto payload only, never TCP/TLS.
* FastAPI response bytes (`/health`, `/api/*`, SPA/static) are not measured at
  all. The former Appearance image route was removed by `d2343bf`, so it now
  contributes zero bytes and zero requests; its historical Storage objects
  still require owner cleanup (see the previous delivery report).
* The task dump every 60 s is logging volume, not network egress; it must not
  be added to Render's metric.

## 4. Instrumentation implemented (next measurement)

`backend/observability/egress_attribution.py` now adds, inside the existing
five-minute flush and behind the same `RENDER_EGRESS_ATTRIBUTION=1` flag:

* per-request **call-site labels** for the one shared Supabase client, set on
  the worker thread (`task_event_query`, `scheduler_wake`,
  `scheduler_recovery`, `task_repository`); unknown labels become `other`;
* HTTP **method counts** (GET/POST/PATCH/PUT/DELETE/HEAD/OTHER), which separate
  body-less reads from writes;
* Telegram **NewMessage counts** by direction and chat class (private / group /
  channel / other) and raw **update constructor counts** (sanitized, bounded);
* one aggregated line per update/method key plus totals, at most every 5
  minutes, with no message content, ids, URLs, headers or payloads.

No second scheduler, executor, client, update loop or transport was added.

## 5. Exact next measurement after deployment

Observe one or more five-minute windows with the flag enabled:

1. Compare `update=new_message_in_*` with
   `category=supabase_rest label=task_event_query operation_count`. A ratio
   near 1 proves the per-message query is the request-rate driver; far fewer
   task-event requests than messages means another caller is responsible.
2. Read `method=GET` vs `POST/PATCH` and `operation_count` vs
   `http_requests`: GET-dominant windows confirm body-less reads are the
   volume; writes point at occurrence/claim persistence instead.
3. Compare `update=Update*` counts with `NewMessage` counts: a large gap is
   update traffic that never reaches the task event query and is therefore
   only visible in Render's wire metric.
4. Compare `telegram_self_transport`/`telegram_helper_transport` bytes with
   the Render metric before attributing the remainder to HTTP framing.
5. Only after that evidence, decide whether to stop querying for every message
   (e.g. skip when no event task exists) and re-measure. Do not claim a
   bandwidth reduction before the second observation window.

Part 3's "Appearance image renditions" row is superseded by the image
feature removal (`d2343bf`): the route and Storage access no longer exist.
