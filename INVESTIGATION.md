# INVESTIGATION — Render bandwidth usage, the accounting gap, and the Bandwidth panel

**Date:** 2026-12-01

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), `main`

**Base commit examined:** `f43de9cce1b0f62e9b859fb29536b5359ddbcc50`
(`origin/main` at the start of this task)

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

---

## 2. What each source measures (VERIFIED)

| Source | Boundary | Period | Scope |
|---|---|---|---|
| Render `/v1/metrics/bandwidth` | All service egress the platform classifies | Hourly points, current UTC month (query clamped to 29 days) | Per Render service |
| Render `/v1/metrics/bandwidth-sources` | `total` and its `http`/`websocket`/`nat`/`privatelink` classes | Hourly points | Per Render service |
| Governor (`outbound_bandwidth_service`) | Upload payload it **admitted** through the guarded seams | UTC day / UTC month | Process + durable state |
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
| Telegram media uploads (Deep Save, albums, bulk send, renames, AI attachments) | The full media payload is uploaded to Telegram. Albums multiply by member count. | **Yes** (Governor) |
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
* **"Emergency Egress" is reported as "Egress Containment"** because this build
  has no separate Emergency Mode. The category shows the real Governor policy
  tier, durable floor, effective monthly observation, trust state and in-flight
  large transfers, and states that no threshold or admission rule is changed.

---

## 8. Validation

* `tests/test_bandwidth_panel.py` (18 tests) and
  `tests/test_render_bandwidth_panel.py` (3 tests): overview composition under
  the caption ceiling, every category's composed text under the ceiling, all
  categories collapsed, one-at-a-time opening, Back, Refresh, owner rejection,
  stale keys, missing metrics, media/transport separation, HTTP aggregation,
  policy display, containment wording, traffic-source display, caption retry.
* Related suites (`test_egress_attribution`, `test_egress_nat_attribution`,
  `test_render_bandwidth_service`, `test_render_bandwidth_sources_diagnostic`,
  `test_outbound_bandwidth_governor`, `test_outbound_bandwidth_policy`,
  `test_outbound_transfer_concurrency`, `test_outbound_upload_governance`):
  281 passed, 2 failed — both pre-existing and environment/date dependent (see
  §9).
* Full suite: **8,279 passed, 27 skipped, 6 failed** — the same six failures the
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

---

# Part 2 — NAT egress attribution (prior investigation, preserved)

**Date:** 2026-12-01

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS)

**Branch:** `main`

**Base commit examined:** `a7570cb001a5b552f7f133fb955336ea66c8e79d`
(source references re-checked at that commit; the investigation began at
`050446f379920d8643d01d43a450b4bb0c1b64fe`)

**Stage:** B1/B2 — NAT attribution investigation and the smallest supporting
instrumentation

**Status:** Investigation complete; a bounded, opt-in attribution seam is
implemented, tested offline and not deployed. No Governor threshold, policy,
cadence or feature behavior changed.

No Render API, Supabase project, Telegram account, AI provider or web endpoint
was contacted. No SQL was executed and no traffic was generated. The historical
NAT/HTTP percentages quoted below are context supplied with the task; this
workspace holds no stored diagnostic result and no `RENDER_API_KEY`, so they
were **not** re-measured here.

**Evidence labels:** **VERIFIED** = read directly from the current source at
the base commit. **MEASURED** = an actual local, offline measurement.
**ESTIMATED** = arithmetic from verified constants. **UNKNOWN** = not
establishable from the workspace.

---

## 1. Executive summary

1. **Render cannot break NAT down.** The service exposes a monthly bandwidth
   total (`/v1/metrics/bandwidth`) and a source-class split
   (`/v1/metrics/bandwidth-sources`) whose only label is `trafficSource`, one of
   `total`, `http`, `websocket`, `nat`, `privatelink`. There is no destination,
   connection, host, protocol or per-subsystem breakdown. Once bytes are
   classified as `nat`, Render offers no further decomposition. **VERIFIED.**
2. **NAT is therefore not attributable from platform data alone.** It can only
   be estimated from inside the process, at the boundaries where the process
   hands bytes to a transport.
3. **A reliable, bounded seam exists for the dominant candidate.** All Telegram
   traffic — update reception, RPCs, media parts — travels over the Telethon
   `Connection` objects. A counting subclass of the configured connection
   therefore sees the MTProto payload bytes for both the self account and the
   helper account, without packet capture, a proxy or a second client.
   **VERIFIED** against Telethon 1.43.0 (`ConnectionTcpFull.send/recv`).
4. **HTTP payloads are already measured** by the opt-in
   `RENDER_EGRESS_ATTRIBUTION` hooks (exact request `Content-Length` and consumed
   response bytes). Combining those bodies with the new transport counters gives
   a defensible attribution of *measured application traffic* and a quantified
   residual.
5. **What this is not.** It is not an exact NAT meter. The transport counter
   sees the framed MTProto payload handed to the connection codec; it does not
   see TCP/IP headers, TLS records, DNS, retransmissions or connection setup.
   The residual (`Render total − measured transport − measured HTTP bodies`) is
   reported as a residual, never as a category, and may be negative when
   Render's figure is partial or the measurement windows differ.
6. **The mechanism is opt-in and off by default.** With
   `RENDER_EGRESS_ATTRIBUTION` unset, the factory returns the original
   `ConnectionTcpFull` class and the clients are constructed exactly as before.
   **VERIFIED** by test.

---

## 2. Root technical limitation: why NAT was previously unclassified

The existing diagnostic correctly separates Render's egress into source classes,
but a source class is not a destination. `nat` is a bucket, not an attribution:

- Render reports one series per `trafficSource` for one service.
- The application's existing counters measured **payload**, not wire bytes:
  HTTP bodies through `httpx` hooks, Telegram media through Telethon's progress
  callbacks. Those counters explain only part of the HTTP payload class and none
  of the MTProto control/update traffic that shares the NAT connection.
- Ordinary application counters cannot see TCP/IP headers, TLS records, DNS
  queries, retransmissions or connection establishment, and they cannot see
  traffic generated inside a library that does not expose a request boundary.

Consequently the previous breakdown left NAT as one opaque 99.75% bucket even
though the application itself is the only producer of that traffic. The missing
piece was not a better platform query; it was a **transport boundary** inside
the process.

The historical diagnostic window (`RENDER_BANDWIDTH_SOURCES_DIAGNOSTIC=1`,
`_WINDOW_START` 2026-11-07 to `_WINDOW_END` 2026-11-13) and the current-month
mode both read the same source-class series. Neither can produce a finer split
because Render does not publish one. **VERIFIED** from
`backend/services/render_bandwidth_sources_diagnostic.py`.

---

## 3. What Render actually exposes (source-verified)

| Capability | Endpoint / symbol | Granularity | Limits |
|---|---|---|---|
| Service bandwidth total | `/v1/metrics/bandwidth` (`render_bandwidth_service.py`) | one series for the service, daily/monthly bytes | 8 s timeout; 29-day lookback; partial-month flags; duplicate timestamps rejected |
| Bandwidth by source class | `/v1/metrics/bandwidth-sources` (`render_bandwidth_sources_diagnostic.py`) | one series per `trafficSource` | same window/lookback limits; opt-in diagnostic; read-only |
| Source classes | `_TRAFFIC_SOURCES = ("total","http","websocket","nat","privatelink")` | aggregate per class | no destination, host, port, connection or service label |
| Destination-level data | — | **not exposed** | no API in the inspected source reads one |
| Protocol-level data | — | **not exposed** | `http` vs `websocket` vs `nat` is the finest class |
| Per-connection data | — | **not exposed** | no connection identifiers |

Both readers validate that the label `resource` (or `service`) equals the
Render-injected `RENDER_SERVICE_ID`, so the metric can only be read for this
service. Neither reader accepts a caller-supplied service id. **VERIFIED.**

Interpretation of the classes is only as precise as the label name: `nat` is
traffic that Render classifies as NAT, not necessarily "all Telegram traffic".
The documentation available inside the repository does not define whether an
outbound HTTPS API call is counted as `http` or `nat`; therefore this
investigation does **not** equate either class with a subsystem.

---

## 4. Network paths inspected

| Path | Transport | Can the process count its bytes? | Existing coverage |
|---|---|---|---|
| Telegram self account: updates, RPCs, control | MTProto over TCP (Telethon `ConnectionTcpFull`) | **Yes**, at `Connection.send/recv` | new transport counter |
| Telegram self media upload/download | same MTProto connection | **Yes** at transport; payload separately via progress callback | transport + `telegram_upload` / `record_telegram_download` |
| Telegram helper account: RPCs, inline results, panel edits | MTProto over TCP | **Yes**, same seam, separate bucket | new transport counter |
| Supabase PostgREST | HTTPS via `httpx` (HTTP/1.1 pinned) | **Yes**, request body / consumed response body | existing HTTP hooks |
| Supabase Storage | HTTPS via `httpx` | **Yes**, same hooks | existing HTTP hooks |
| AI providers, discovery | HTTPS via `httpx` | **Yes**, same hooks | existing HTTP hooks |
| STT/TTS providers | HTTPS via `httpx` | **Yes**, same hooks | existing HTTP hooks |
| Render metrics API | HTTPS via `httpx` | **Yes**, same hooks | existing HTTP hooks |
| Web search | HTTPS via `httpx` | **Yes**, same hooks | existing HTTP hooks |
| Web server responses (SPA, guide, appearance image) | inbound request → response body | **No** app-side egress counter; Render counts the response | none |
| DNS | resolver, library-internal | **No** | none |
| TLS records / TCP-IP headers / retransmits | kernel/stack | **No** (without packet capture) | none |

Telethon constructs one TCP connection per client and multiplexes every RPC and
media part over it; the helper bot uses a second client and therefore a second
connection. No proxy or custom transport is configured in either factory.
**VERIFIED** (`backend/bot/client.py`, `backend/helper/client.py`).

---

## 5. Attribution feasibility

### 5.1 Mechanisms evaluated

| Mechanism | Verdict | Reason |
|---|---|---|
| Render `/bandwidth-sources` | Insufficient | source class only; no destination split |
| Application payload counters alone | Insufficient for NAT | measure payload, not wire; miss control/update traffic |
| Packet capture / eBPF / privileged networking | Rejected | not supported by the Render runtime model and out of scope |
| Forward proxy | Rejected | adds a hop, new failure mode and its own traffic; not justified |
| `httpx` event hooks | Adopted (already exists) | exact body sizes at the request boundary, no packet inspection |
| Telethon `Connection` subclass | **Adopted** | sees all MTProto payloads for both clients, delegates unchanged |
| `MTProtoSender` instrumentation | Rejected | deeper coupling and does not add destination information |

### 5.2 What is measurable, and how exactly

- **Telegram transport bytes**: `len(data)` on `Connection.send` after the base
  call accepts it, and `len(data)` on `Connection.recv` when it returns a
  frame. This is the framed MTProto payload; the TCPFull 4-byte length prefix
  (when that mode is used), TCP/IP headers, TLS (if a proxy adds it), DNS and
  retransmissions are **not** included. It is exact for what the codec was
  handed, not for link-layer bytes.
- **HTTP outbound bodies**: `Content-Length` of the request httpx actually
  sends, including JSON/multipart framing. Headers, TLS and TCP are excluded.
- **HTTP inbound bodies**: bytes consumed by the application; separate channel,
  never added to egress.
- **Media payload**: existing progress/down­load trackers; a **subset** of the
  Telegram transport, reported for visibility and never added to it.

### 5.3 What remains impossible without provider support

Destination-level NAT attribution, per-connection breakdown, DNS bytes,
retransmission volume, TLS/TCP overhead, and a split of Telegram transport into
"updates vs RPC vs media" beyond the media payload subset. These are stated as
limitations, not estimated into the report.

---

## 6. Selected mechanism

**A counting subclass of the configured Telethon `Connection`, installed only
when `RENDER_EGRESS_ATTRIBUTION=1`, plus a bounded report line built from the
existing counters.**

Why this is the smallest viable design:

- It reuses the existing opt-in flag, lock, window/month model, reset semantics
  and flush lifecycle. No new scheduler, client, loop, task or poll.
- It adds no network request. The bytes are counted where the library already
  hands them to the socket; nothing is read, copied or re-sent.
- It preserves the exact connection class, its constructor, proxy support and
  error behavior. Disabled, the factory returns the original class unchanged.
- It measures the only path that can plausibly dominate NAT (the long-lived
  Telegram MTProto connections) and keeps the already-measured HTTP bodies
  separate.

Categories:

| Category | Meaning |
|---|---|
| `telegram_self_transport` | outbound/inbound framed MTProto bytes for the self account |
| `telegram_helper_transport` | the same for the helper bot |
| `telegram_self_upload` | media payload uploaded (existing; subset of transport) |
| `telegram_download` | media payload downloaded (existing; inbound only) |
| `supabase_rest`, `supabase_storage`, `ai_provider`, `ai_discovery`, `stt_provider`, `tts_provider`, `render_api`, `other_known_http` | HTTP request bodies (existing) |

Report shape (one line per flush, fixed fields, no free text):

```
[EGRESS_ATTRIBUTION_REPORT] window=… method=telethon_transport+http_body
scope=process coverage=partial period_start=… period_end=…
telegram_self_out_bytes=… telegram_self_in_bytes=…
telegram_helper_out_bytes=… telegram_helper_in_bytes=…
telegram_media_payload_out_bytes=… telegram_download_payload_in_bytes=…
other_http_out_bytes=… other_http_in_bytes=…
render_monthly_bytes=… attributed_month_bytes=… residual_bytes=…
note=transport_excludes_tcp_tls_dns_retransmits
```

`residual_bytes` is `render_monthly_bytes − (transport outbound month + other
HTTP outbound month)`. It is `-` when Render's value is unavailable, and it is
never assigned to a category. It can legitimately be negative when the month is
partial or the two windows do not align.

**Reset behavior:** window counters flush at most every 300 s through the
existing heartbeat, month counters roll on the UTC month, and all counters reset
to zero on process restart. Nothing is persisted; a restart is a new measurement
period, exactly as the module already documents.

---

## 7. Overhead

| Resource | Cost |
|---|---|
| Network | **None** — no request is made for attribution |
| CPU | one `len()` plus one short lock-protected dict update per `send`/`recv` frame; disabled by default |
| Memory | two categories × five integers × two windows (window + month) |
| Logging | at most one aggregate line per 300 s (existing flush), plus the new single report line at the same flush; no per-frame logs, no payload content |
| Latency | a bounded lock hold (microseconds) after the base send/recv completes; no extra await on the I/O path beyond the counter |
| Failure impact | every measurement path is wrapped; a failure increments the existing bounded `measurement_failures` and never changes the transfer |

During a large media transfer the counter is exercised once per MTProto frame
(part), not once per byte. That is the lowest practical granularity at this
seam.

---

## 8. Remaining unknowns and what live data must resolve

| Question | Status | Evidence needed |
|---|---|---|
| What share of Render's `nat` is Telegram self transport? | **UNKNOWN** | enable the flag in production for a full UTC month; compare `telegram_self_out_bytes` with `bandwidth-sources` `nat` |
| What share is the helper bot? | **UNKNOWN** | same run, `telegram_helper_out_bytes` |
| What share is outbound HTTP (Supabase, AI, STT/TTS)? | **UNKNOWN** | `other_http_out_bytes` vs `nat`/`http` classes and the total |
| How large is TLS/TCP/DNS/retransmission overhead? | **UNKNOWN** | residual over a month, with the platform total not partial |
| Which Telegram operation dominates: updates, RPCs or media? | **UNKNOWN** | media payload subset gives a lower bound only; a finer split would need sender-level tagging, not implemented |
| Does Render count outbound API calls as `nat` or `http`? | **UNKNOWN** | compare a known HTTP-only period against both classes |
| Is the historical 99.75% NAT figure still representative? | **UNKNOWN** | a fresh `bandwidth-sources` read over the same window |

No optimization decision is justified until at least the first four rows have
live data.

---

## 9. Explicit non-goals honored

No packet capture, proxy, second client, extra update loop, scheduler, daemon or
periodic poll was introduced. No Governor threshold, percentage, hard limit,
reservation, admission policy, concurrency limit, size threshold or slot was
changed. No scheduling, polling, AI quota, media quota or Telegram behavior was
changed. No feature was disabled or throttled. No SQL, migration or Supabase
change was made. No deployment was performed. `DATABASE_ARCHITECTURE.md` was not
modified.
