# NAT Egress Attribution — Investigation and Selected Mechanism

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
