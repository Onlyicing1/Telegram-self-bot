# Implementation Report — Bandwidth panel redesign and Render usage investigation

**Date:** 2026-12-01

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), `main`

**Base commit:** `f43de9cce1b0f62e9b859fb29536b5359ddbcc50` (`origin/main`)

**Status:** Implemented, tested locally, **not deployed**. No Render API,
Supabase, Telegram or provider request was made from this workspace.

---

## 1. Investigation outcome

The Render total and the Governor total are different measurements, and no
amount of panel work can make them equal:

* **Render** reports service egress (traffic classes `http`, `nat`,
  `websocket`, `privatelink`); its only breakdown is the traffic class.
* **The Governor** records the upload payload it admitted through its guarded
  seams. Panel edits, MTProto updates/keepalives, FastAPI responses, appearance
  image renditions, provider/Supabase request bodies and every small ungoverned
  action are outside it by construction.
* **Egress attribution** (opt-in, OFF by default) can measure framed MTProto
  bytes and HTTP bodies, but it is process-scoped and resets on restart.

The ~500 MB reported in under 24 hours is therefore **not explained** by this
work, and no bandwidth saving is claimed. `INVESTIGATION.md` Part 1 records the
verified coverage gaps, the candidate families, the arithmetic and the exact
missing evidence: Render's traffic-class split for the same window and/or a
month of the opt-in counters. The new panel surfaces both when they exist.

## 2. Panel rendering fix

**Cause (verified):** `appearance_service.apply_to_inline_results` delivers an
eligible main page (`PAGE_DEFAULTS` includes `settings`) as an inline PHOTO
result whose `send_message` is `InputBotInlineMessageMediaAuto`. The Bandwidth
panel is a Settings child, so opening it edits that photo message through
`panels._safe_edit`. Telegram caps a media caption at 1024 characters; the
previous dual-source body exceeded it with its notes/notice, and the edit failed
with "caption too long".

**Fix at two levels:**

1. `backend/bot/handlers/bandwidth.py` composes every view under
   `CAPTION_SAFE_CHARS = 900` (title included). The composer is a hard bound at
   a line boundary and appends `… _trimmed to fit Telegram's caption limit._`
   when it trims — content is never dropped silently.
2. `backend/helper/panels.py` adds `CAPTION_LIMIT_CHARS`, `_fit_caption` and
   `_is_caption_too_long`; `_safe_edit` now detects a caption rejection, retries
   the same edit once with the text bounded to the caption ceiling and logs the
   trim. This protects every panel navigated from a photo main page, not only
   Bandwidth, and the trimmed view is what the render cache records.

The panel never sends a second message for a refresh, never changes the message
type, and keeps the existing callback router and registries.

## 3. Category UI

`backend/bot/handlers/bandwidth.py` owns the panel; `misc.py` keeps only the
Settings entry row and delegates registration.

| Category | Data (existing source only) |
|---|---|
| Render Usage | `render_bandwidth_service` (today/month/latest point/points/coverage) + the last `bandwidth-sources` diagnostic summary when enabled |
| Telegram Self Traffic | `egress_attribution` self transport + self payload/download categories |
| Helper Traffic | helper transport + helper payload |
| HTTP Traffic | non-Telegram attribution categories, top outbound labels, inbound and unmeasured counts |
| Governor Accounting | `get_outbound_usage()` + the cached policy snapshot (tier, effective month, floor, trust, measurement status) |
| Egress Containment | policy tier/floor/trust, measurement status and `large_transfers_in_flight()` |
| Daily Statistics | governor daily vs Render daily, same-day difference when both are available |
| Monthly Statistics | governor month/limits/remaining vs Render month + coverage, month difference, tier/floor |
| Diagnostics | attribution state/window, residual vs Render, unmeasured/failed counters, measurement limitations, traffic-class limitation |

Behaviour:

* Overview only: Render total, Governor total, same-month difference when
  calculable, period, freshness, attribution state, one button per category.
  **Nothing is expanded by default.**
* A category opens only via its own button (`panel:bandwidth_view:<key>`); an
  unknown/stale key returns the overview with an explicit notice.
* Back returns to the category list (the child panel's parent); Home/Close are
  the standard navigation rows; Refresh (`action:bandwidth_refresh:<key>`)
  re-reads only the selected view.
* Missing values are shown as unavailable / "not calculable", never as zero.
* Transport and media payload are always displayed separately; the media figure
  is labelled a subset and is never added to transport. Inbound is never added
  to outbound.
* "Emergency Egress" is rendered as **Egress Containment** and states that no
  separate Emergency Mode exists in this build.

## 4. Supporting change

`backend/services/render_bandwidth_sources_diagnostic.py` keeps a **bounded
in-memory snapshot** of its last run (fixed counters, timestamps and per-source
totals only — no hourly series, payload, key or URL) and exposes
`last_snapshot()`. The Render Usage category shows that split read-only; the
panel itself issues no diagnostic request.

## 5. What was deliberately not changed

No Governor threshold, percentage, limit, reservation, admission rule,
concurrency bound, size threshold or slot behaviour. No polling or scheduler
cadence, no new loop, task, executor or daemon. No Telegram client/transport
configuration, no new network request on any existing path, no feature
availability change. No SQL, Supabase schema, configuration or deployment.

## 6. Tests

* New `tests/test_bandwidth_panel.py` (18 tests) and rewritten
  `tests/test_render_bandwidth_panel.py` (3 tests) cover: panel registration and
  the Settings entry point; compact overview; every view under the caption
  ceiling (including pathological detail strings); all categories collapsed;
  one category at a time; Back to the menu; Refresh of only the selected view;
  owner authorization (non-owner rejected, owner dispatched); stale category
  fallback; missing metrics not shown as zero; media payload vs transport never
  summed; HTTP aggregation excluding Telegram; cached policy display;
  containment wording; traffic-source display; and the caption-too-long retry.
* Related regression suites (`test_egress_attribution`,
  `test_egress_nat_attribution`, `test_render_bandwidth_service`,
  `test_render_bandwidth_sources_diagnostic`, `test_outbound_bandwidth_governor`,
  `test_outbound_bandwidth_policy`, `test_outbound_transfer_concurrency`,
  `test_outbound_upload_governance`): **281 passed, 2 failed**, both
  pre-existing environment/date artifacts (see §8).
* Full suite: **8,279 passed, 27 skipped, 6 failed** — the same six failures
  present at the base commit.
* `python -m compileall backend tests`: exit 0. `git diff --check`: clean.

## 7. Delivery

The change is committed on top of `f43de9c` and pushed to `origin/main` without
rebase or force-push; the working tree was verified afterwards. The commit SHA
and the remote verification are recorded in the session's delivery record and
in `git log -1`.

## 8. Remaining limitations

* The ~500 MB usage is **not attributed and not fixed**; only exposed better.
* Attribution counters are opt-in and process-scoped; they are empty until
  `RENDER_EGRESS_ATTRIBUTION=1` is set and reset on every restart.
* FastAPI response bytes are still unmeasured by the application (Render's
  `http` class is the only source for them).
* Render's hourly points lag and its monthly window is clamped to 29 days, so a
  same-day/month difference in the panel is indicative, not final.
* Pre-existing test failures: `test_database_architecture_doc`,
  `test_database_setup_order`, `test_private_message_db_security`,
  `test_task_scheduler::test_recovered_interrupted_occurrence_is_picked_up_by_run_once`,
  `test_render_bandwidth_sources_diagnostic::test_maybe_run_is_bounded_to_six_hours`
  (fresh-VM `time.monotonic()` is below the six-hour interval),
  `test_outbound_bandwidth_policy::test_utc_month_rollover_ignores_the_previous_month_floor`
  (hard-coded "next month" is now the current month).

---

# Part 2 — NAT egress attribution report (prior delivery, preserved)

**Date:** 2026-12-01

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), `main`

**Base commit:** `a7570cb001a5b552f7f133fb955336ea66c8e79d`

**Stage:** B1/B2 — investigation plus the smallest supporting attribution seam

**Status:** Implemented, tested offline, **not deployed**. No live traffic,
Supabase, Telegram, provider or Render request was made.

---

## 1. What was established before implementation

1. Render exposes a service-level total and a `trafficSource` split
   (`total/http/websocket/nat/privatelink`); there is **no destination,
   connection, host or protocol breakdown**. NAT cannot be decomposed from
   platform data. See `INVESTIGATION.md` §3.
2. The existing opt-in meter measured HTTP bodies and Telegram media payloads
   but nothing on the MTProto connection itself, which is the path that carries
   updates, RPCs and media for both the self and helper accounts.
3. Telethon 1.43.0 routes every client through a `Connection` object
   (`ConnectionTcpFull` by default), and `TelegramClient` accepts a `connection`
   class. That is the lowest-risk boundary that sees all of a client's traffic
   and still delegates unchanged.

Attribution is therefore **exact for the payload handed to the transport and to
httpx**, **approximate for link-layer bytes**, and **impossible for
destination-level NAT** with the available platform capabilities. The report
states this rather than inventing a split.

---

## 2. Exact implementation

### 2.1 Transport counters — `backend/observability/egress_attribution.py`

- New closed categories `telegram_self_transport` and
  `telegram_helper_transport`.
- New transport state, kept **separate** from payload buckets:
  `outbound_bytes`, `inbound_bytes`, `send_operations`, `recv_operations`,
  `connections` — for the current window and the UTC month.
- `_add_transport(category, direction, byte_count, connection=…)`:
  lock-guarded, integer-bounded, never raises; rolls the month; triggers the
  existing bounded flush. It is not called when measurement is disabled.
- `telegram_connection_class(base, category)`: returns `base` unchanged unless
  `RENDER_EGRESS_ATTRIBUTION` is exactly `"1"` and the category is a transport
  category. Otherwise it returns a subclass that:
  - counts `len(data)` **after** the base `send` accepts the frame;
  - counts `len(data)` for a non-empty `recv` frame;
  - counts each connection construction;
  - delegates every call to `super()` unchanged.
  It never reads or copies payload contents and never creates a connection.
- `snapshot()` adds `transport`, `transport_month`, `transport_totals`,
  `transport_month_totals`.
- `_reset_window_locked()` and `reset()` clear transport window/month state;
  `_roll_month_locked()` clears the transport month.
- `flush()`, `flush_due()`, `heartbeat_tick()` and `_maybe_flush_locked()` now
  treat transport activity as activity, so a process that only carries Telegram
  traffic still emits its bounded report.
- `_emit_locked()` adds one `[EGRESS_ATTRIBUTION_REPORT]` line per flush with
  fixed fields (see `INVESTIGATION.md` §6), including:
  - per-client outbound/inbound transport bytes;
  - media payload and download payload as labelled subsets;
  - other HTTP outbound/inbound body bytes;
  - `render_monthly_bytes`, `attributed_month_bytes`, `residual_bytes`;
  - `coverage=partial`, `method=telethon_transport+http_body`,
    `note=transport_excludes_tcp_tls_dns_retransmits`.

**No double counting:** transport bytes and payload bytes live in different
channels and are never summed. `attributed_month_bytes` is transport outbound
plus **non-Telegram** HTTP request-body bytes only. Media payload is a subset of
transport and is excluded from that sum.

### 2.2 Client wiring — `backend/bot/client.py`, `backend/helper/client.py`

Both existing `TelegramClient` constructions now pass

```python
connection=egress.telegram_connection_class(
    ConnectionTcpFull, egress.<SELF|HELPER>_TRANSPORT
)
```

No client, session, loop or connection is added. When the flag is off, the
factory returns `ConnectionTcpFull` itself, which is Telethon's default, so the
constructed client is identical to before. When on, the subclass preserves the
constructor signature, proxy support and exception behavior.

### 2.3 Tests — `tests/test_egress_nat_attribution.py`

22 offline tests covering:

- disabled and non-`"1"` values return the base class;
- unknown categories are never wrapped;
- outbound/inbound counted separately, with exact byte and operation counts;
- self and helper buckets stay separate;
- send failure propagates and counts nothing;
- 200 concurrent sends count exactly;
- media payload and transport are not double counted;
- download bytes stay inbound and out of payload egress;
- reset clears window and month; month rollover starts a fresh month;
- the report contains fixed fields and a correct residual;
- no payload contents appear in the report;
- unavailable Render data yields `-`, not a fabricated number;
- both client factories pass an attributed `ConnectionTcpFull` subclass.

---

## 3. Categories and confidence

| Category | Measurement | Confidence |
|---|---|---|
| Telegram self transport out/in | framed MTProto payload at `Connection.send/recv` | **exact at the codec boundary** |
| Telegram helper transport out/in | same, separate bucket | **exact at the codec boundary** |
| Telegram media payload | existing progress tracker | exact payload; **subset**, not additive |
| Telegram downloads | existing completed-payload recorder | exact payload; inbound only |
| Supabase / AI / STT / TTS / Render / other HTTP | httpx request body and consumed response | **exact body bytes** (no headers/TLS/TCP) |
| Link-layer overhead (TCP/IP, TLS, DNS, retransmits) | not measured | **in residual only** |
| Destination-level NAT split | not measurable with Render APIs | **unavailable** |

Measurement period: process lifetime, with a window flushed at most every 300 s
and a UTC-month bucket for reconciliation. Everything resets on restart; nothing
is persisted.

---

## 4. What was deliberately not changed

- No Governor threshold, percentage, hard limit, reservation, admission policy,
  concurrency limit, size threshold or transfer slot.
- No scheduling, wake/poll cadence, retry policy or execution semantics.
- No AI quota, media quota or feature behavior.
- No Telegram, Supabase or provider request path beyond the counting subclass
  that delegates unchanged when enabled.
- No database, SQL, migration, configuration or environment variable.
- No deployment; no `DATABASE_ARCHITECTURE.md` change.
- No optimization and no traffic reduction: this change only observes.

---

## 5. Validation performed

| Check | Result |
|---|---|
| New focused suite `tests/test_egress_nat_attribution.py` | **22 passed** |
| `tests/test_egress_attribution.py` | **48 passed** |
| `tests/test_outbound_bandwidth_governor.py` | **35 passed** |
| `tests/test_outbound_transfer_concurrency.py` | **10 passed** (in the 115-test combined run with the focused, attribution and Governor suites) |
| `tests/test_bandwidth_panel.py` | **26 passed** |
| `tests/test_render_bandwidth_service.py` | **7 passed** |
| `tests/test_render_bandwidth_sources_diagnostic.py` | 45 passed, **1 failed** (`test_maybe_run_is_bounded_to_six_hours`) — **reproduced at base** |
| `tests/test_outbound_bandwidth_policy.py` | 72 passed, **1 failed** (`test_utc_month_rollover_ignores_the_previous_month_floor`) — **reproduced at base**; date-dependent (today is the 1st) |
| `tests/test_render_bandwidth_panel.py` | collection error from a pre-existing circular import — **reproduced at base**; does not occur in full-suite order |
| Full suite | **8,283 passed, 27 skipped, 6 failed** in 223.4 s |
| `compileall` on the four touched Python files | exit 0 |

The six full-suite failures are the five previously recorded pre-existing
failures plus the date-dependent Governor rollover test; each was reproduced at
`a7570cb` or is in the recorded pre-existing set. No failure was introduced by
this change.

**Not performed:** live Render measurement, production enablement, network
capture, load test, and any Supabase/Telegram/provider call. `git diff --check`
was run on the delivered tree (exit 0).

---

## 6. Live verification

None. The seam is disabled unless the owner sets
`RENDER_EGRESS_ATTRIBUTION=1`; production behavior is therefore unchanged by
default. The following must be collected live before any optimization decision:

1. One full UTC month with the flag enabled.
2. `EGRESS_ATTRIBUTION_REPORT` lines for at least one complete month.
3. `bandwidth-sources` (`total/http/websocket/nat/privatelink`) for the same
   month.
4. The residual, and whether Render's month is partial.

Only then can the share of NAT attributable to Telegram self, helper and
outbound HTTP be stated, and only then is a hotspot optimization justified.

---

## 7. Git delivery

Delivered as a single commit on top of `a7570cb` containing:

- `backend/observability/egress_attribution.py`
- `backend/bot/client.py`
- `backend/helper/client.py`
- `tests/test_egress_nat_attribution.py`
- `INVESTIGATION.md`
- `IMPLEMENTATION_REPORT.md`
- `ROADMAP.md` (minimal B1/B2 status only; B3–B6 and all unrelated entries
  preserved)

Push and remote verification results are reported in the session summary:
commit SHA, `origin/main` HEAD, ancestry check, and final local working-tree
state.

---

# Appendix — Prior delivery record (preserved)

The following is the Egress Guard v1 implementation report as delivered on
2026-11-29/30, including its correction section. It is preserved unchanged
because the code it documents remains in the repository.

# IMPLEMENTATION REPORT — Egress Guard v1 (2026-11-29)

## 1. Summary

Egress Guard v1 is a narrowly scoped deployment-protection delivery on top of
the **existing** outbound governor. It adds the one verified missing protection:
a process-wide bound on **concurrent large uploads**. It changes no quota
threshold, tier percentage, monthly limit, schedule, feature availability or
transport behavior, and it adds no scheduler, worker, executor, lifecycle owner
or second quota authority.

| Item | Value |
|---|---|
| Repository / branch | `Onlyicing1/Telegram-self-bot` / `main` |
| Base commit | `5fa81c3` (`docs: record verified B1 delivery commit`) |
| Delivered files | governor, two upload call sites, one upload call site, 2 test files, 3 documents |
| Enablement | none required (the bound is part of the governor); attribution stays behind `RENDER_EGRESS_ATTRIBUTION=1` |
| Byte saving claimed | **none** — this is a risk bound, not an optimization |

## 2. Implemented

### 2.1 `backend/services/outbound_bandwidth_service.py`

New, process-wide, ownership-based admission bound for **large governed uploads**:

| Constant | Value | Meaning |
|---|---|---|
| `MAX_CONCURRENT_LARGE_TRANSFERS` | `1` | at most one large upload in flight per process |
| `LARGE_TRANSFER_MIN_BYTES` | `8 * 1024 * 1024` | smaller payloads are not "large" and never take a slot |
| `REFUSAL_TRANSFER_BUSY` | `large_transfer_already_in_flight` | structured refusal reason |

API (all on the existing governor module):

- `large_transfer_slot(category, byte_count)` — context manager held across the
  reservation **and** the upload RPC; releases on success, refusal, failure and
  cancellation.
- `acquire_large_transfer_slot(...)` — returns a token for a large payload,
  `None` below the threshold, and raises `OutboundTransferBusyError` when the
  bound is reached.
- `release_large_transfer_slot(token)`, `large_transfers_in_flight()`.

`OutboundTransferBusyError` subclasses the existing
`OutboundBandwidthPolicyError`, so every existing bounded refusal path already
handles it (Deep Save reports an honest failure, rename reports "nothing was
renamed"). It carries the action class, tier, effective month, the in-flight
count and a content-free reason — never a payload, filename, chat id or
credential. Nothing waits or queues; nothing retries.

Ordering is deliberate: the slot is taken **before** the reservation, so a
refused concurrent transfer never records bytes it will not send (reservations
are never refunded).

### 2.2 Upload seams wired

| File | Seam |
|---|---|
| `backend/services/save_service.py` | Deep Save single upload (`send_file`) and each album member upload (`upload_file`), via one small lazy-import helper |
| `backend/services/retrieve_service.py` | File-name re-upload (a real `send_file` of the downloaded media) |

Voice notes and AI attachments are governed but intentionally not wired: they
are produced payloads far below the 8 MiB large-transfer threshold, so a slot
would always be a no-op.

### 2.3 Tests

| File | Tests | Covers |
|---|---|---|
| `tests/test_outbound_transfer_concurrency.py` (new) | 7 | threshold (small and text payloads never bounded), one-at-a-time admission, refusal type + reason code, release on success/exception, lease reclamation, content-free refusal |
| `tests/test_save_album_view_once_progress.py` (extended) | 3 | a second large Deep Save is refused **before** any upload and persists nothing; a large save holds then releases the slot; an ordinary photo is never blocked by an unrelated large transfer |

Existing governor, policy, attribution, governance and Render tests are
unchanged and still pass.

## 3. Feature preservation

| Feature | Effect |
|---|---|
| Text / owner control / panels | Unaffected — text is exempt and never takes a slot |
| Ordinary (small) media: photos, short voice notes, small documents | Unaffected — below the 8 MiB large-transfer threshold |
| Deep Save, album save, rename re-upload | Available; only a **second simultaneous large** transfer is refused, and it can be retried when the first ends |
| AI, STT/TTS, OCR, Supabase, automation | Unchanged in availability and behavior |
| Staged policy and 4 GB hard limit | Unchanged |
| Schedules, intervals, polling, task cadence | Unchanged |

The only new user-visible outcome is a bounded "large transfer already in
flight; retry when it finishes" refusal for a concurrent large upload.

## 4. Protection behavior

- **Triggers.** Any governed upload of ≥ 8 MiB that starts while another large
  governed upload is in flight. The existing monthly tiers and the 4 GB hard
  limit continue to trigger independently.
- **Affected.** Only the second concurrent large upload. The first is untouched.
- **Recovery.** Automatic: the slot is released when the transfer context exits
  (success, refusal, failure or cancellation). There is no timer: a slot belongs
  to the transfer that acquired it, so a slow transfer can never lose its slot
  to a clock and let a second one in (see §10).
- **Measurement failure.** Unchanged from the existing fail-closed contract: an
  unavailable/untrusted/partial monthly measurement refuses non-text payloads;
  an unreadable or unwritable ledger denies the reservation; text remains
  available. The new bound adds no new failure mode beyond its bounded refusal.
- **Crash safety.** The slot table is in-process only (it is an instantaneous
  admission bound, not accounting), so a restart simply starts with no slots
  held.

## 5. Egress attribution

No attribution code changed. The delivered state is:

- **Measured** (application level): outbound HTTP request bodies
  (`Content-Length` of the prepared request), inbound response bodies as they are
  consumed, Telegram file upload progress and downloads, per-category operation
  and failure counts, month-to-date totals.
- **Estimated**: only the `unattributed_difference_bytes` figure in the totals
  line (`Render month − measured month`). The estimate channel for payload bytes
  stays unused because no defensible per-request overhead factor exists.
- **Unknown**: the composition of that residual — MTProto control/framing and
  the helper bot, Storage request framing/downloads, web responses, DNS/TLS/TCP
  and retransmissions.
- **Reconciliation.** Every totals line carries
  `note=application_payload_only_not_render_bandwidth`. The Render platform
  aggregate stays authoritative.

**No NAT composition was established by this stage.** The B1 evidence is carried
forward with its labels in `INVESTIGATION.md` §9.1; the historical NAT ≈99.8 % /
HTTP ≈0.2 % split is MEASURED (historical) and the residual decomposition is
UNKNOWN.

Known attribution limits are documented, not hidden: Telegram retried uploads
are a lower bound (progress restart is not re-counted), HTTP transport failures
without a response are not marked failed, and no trigger/retry dimension exists
yet (`INVESTIGATION.md` G2–G4).

## 6. Validation

```
Focused, slot fix (concurrency, save, governance, policy, attribution):
.venv/bin/python -m pytest -q --asyncio-mode=auto \
  tests/test_outbound_transfer_concurrency.py \
  tests/test_save_album_view_once_progress.py \
  tests/test_outbound_upload_governance.py \
  tests/test_outbound_bandwidth_policy.py \
  tests/test_egress_attribution.py
→ 212 passed, 0 failed

Focused including the Render services:
→ 261 passed, 1 failed (the pre-existing Render diagnostic test below)

Full suite:
.venv/bin/python -m pytest -q --asyncio-mode=auto
→ 8,261 passed, 27 skipped, 6 failed

.venv/bin/python -m compileall -q backend   → exit 0
git diff --check                            → exit 0
```

Baseline before Egress Guard v1 (recorded in `ROADMAP.md` B6): 8,249 passed with
**five pre-existing failures**. Egress Guard v1 added 10 tests (8,259 passed at
`24d9049`). The slot correction changes no test count; the 8,261 run differs only
because `test_40_usage_read_side.py::test_daily_usage_read` is time-of-day
dependent and this run started at 00:31 UTC (see below).

The failures are pre-existing, unrelated and reported separately:

1. `tests/test_database_architecture_doc.py::test_every_migration_file_is_classified_in_the_audit_section`
2. `tests/test_database_setup_order.py::test_the_audited_order_is_recorded_in_the_audit_table`
3. `tests/test_private_message_db_security.py::test_the_documented_counts_match_the_repository`
4. `tests/test_task_scheduler.py::test_recovered_interrupted_occurrence_is_picked_up_by_run_once`
5. `tests/test_render_bandwidth_sources_diagnostic.py::test_maybe_run_is_bounded_to_six_hours`
6. `tests/test_40_usage_read_side.py::test_daily_usage_read` — **time-of-day
dependent, first seen in this run.** It seeds a record `60 * 26` minutes ago and
expects it in "yesterday": at 00:31 UTC, 26 hours earlier is the day before
yesterday, so the assertion is `0 == 40`. The test file is not touched by this
change; it passed in the earlier same-day run and passes after 02:00 UTC.

Evidence 1–5 are unrelated: they are the same five recorded at `5fa81c3`
before this change (ROADMAP B6) and at earlier deliveries; three assert
documentation/inventory counts, one is scheduler-recovery timing, and the fifth
asserts a diagnostic cadence this change never touches. This delivery did not
modify the scheduler, `DATABASE_ARCHITECTURE.md`, the private-message counts, the
Render source diagnostic or `test_40_usage_read_side.py`.

## 7. Delivery

- Base: `5fa81c3`.
- The delivery commit is the commit carrying this report; its SHA is reported
  with the push verification.
- No rebase, force-push or history rewrite. No unrelated file staged. The
  superseded local attribution-correctness work is preserved in a git stash
  (`superseded: egress attribution retry/failure corrections…`) and is not part
  of this delivery.

## 8. Live verification limitations

- Nothing was deployed; no Render environment variable was set.
- The bound was exercised only against offline fakes; no live Telegram transfer
  or Render metric was observed.
- The refusal path's user-facing text was verified in unit tests, not in a live
  panel.
- No byte reduction, NAT composition or quota headroom was measured.
- `RENDER_API_KEY` presence in the Render service is unknown to this workspace.

## 9. Deployment recommendation

**Safe to deploy now**, provided the owner sets the environment variables the
existing governor already depends on:

1. **`RENDER_API_KEY` (required for media).** The monthly measurement cannot be
   `trusted` without it, so the existing fail-closed policy refuses non-text
   outbound actions (Deep Save, media, STT/TTS/OCR, voice, AI attachments).
   Text, Telegram control and the runtime keep working. `RENDER_SERVICE_ID` is
   injected by Render.
2. `RENDER_EGRESS_ATTRIBUTION=1` (recommended). Enables the bounded attribution
   lines so the next month's investigation has data. No request is made by the
   counters themselves.
3. `RENDER_BANDWIDTH_SOURCES_DIAGNOSTIC=1` (optional, forensic). One bounded
   request at startup and every 6 hours, response capped at 512 KiB; it cannot
   delay startup or destabilize the runtime.

No remaining code blocker. The deployment does not guarantee the service stays
online — Render may still suspend or exhaust quota — but it materially reduces
avoidable concurrent-transfer spikes and keeps bounded protection and
attribution running while the residual is investigated.

## 10. Correction (2026-11-30) — slot lease expiry race

Applied to `main` before the scheduled deployment; no behavior, quota, policy or
accounting change beyond the slot's lifetime rule.

- **The race.** The bound shipped with
  `TRANSFER_SLOT_LEASE_SECONDS = 30 * 60`, and both
  `acquire_large_transfer_slot()` and `large_transfers_in_flight()` pruned any
  slot older than that interval. A legitimate large upload can exceed 30
  minutes (a slow or retried multi-hundred-MiB Telegram transfer), so its slot
  could be reclaimed while it was still sending and the next large upload was
  admitted — two large transfers at once, exactly the spike this bound exists to
  prevent.
- **Why the timer was unnecessary.** Every production acquisition goes through
  the `large_transfer_slot` context manager, whose `finally` releases on
  success, exception and `asyncio.CancelledError`. Nothing acquires a slot
  without it, and the table is process-local, so a restart clears it. Automatic
  expiry therefore protected against no real leak while breaking the invariant
  it was meant to enforce.
- **What changed** (`backend/services/outbound_bandwidth_service.py`): removed
  `TRANSFER_SLOT_LEASE_SECONDS`, `_prune_transfer_slots_locked()` and the
  `time` import; `_transfer_slots` is a `set` of live tokens; admission refuses
  purely on live occupancy; release discards the token. Unchanged:
  `MAX_CONCURRENT_LARGE_TRANSFERS = 1`, `LARGE_TRANSFER_MIN_BYTES = 8 MiB`,
  `OutboundTransferBusyError` with `large_transfer_already_in_flight`,
  no wait/queue/retry, context-manager acquisition/release, the three wired
  upload seams, and every governor policy, reservation, measurement and ledger
  path.
- **Why the release semantics are safe.** A slot now lives exactly as long as
  the transfer that owns it: it is created before the reservation, released from
  `finally` after the RPC ends on every exit path including cancellation, and no
  code can reclaim it while that transfer is still running. The trade-off is
  explicit: a transfer that never returns holds the slot (later large uploads
  are refused) until it finishes or the process restarts. Telethon applies its
  own request timeouts, and refusing is the safe failure for a bandwidth bound;
  silently admitting a concurrent large transfer is not.
- **Tests** (`tests/test_outbound_transfer_concurrency.py`, 10 deterministic
  tests, no sleeps): acquisition; refusal of a second concurrent large
  transfer; a held slot surviving repeated admission attempts; the expiry hook
  being gone; release on success, on exception and on task cancellation;
  re-acquisition after exit; small and text payloads never blocked by a held
  slot; and the refusal contract (type, reason code, content-free message).
  Deep Save wiring tests are unchanged and still pass.
- **Remaining limitations.** The bound is per process (per worker), not
  distributed; it was verified offline, not with a live transfer longer than 30
  minutes; and a transfer that never finishes keeps the slot until restart.
