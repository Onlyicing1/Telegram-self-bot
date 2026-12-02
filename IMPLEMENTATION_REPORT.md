# Implementation Report — Bandwidth panel redesign and Render usage investigation

**Date:** 2026-12-01

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), `main`

**Base commits:** `f43de9cce1b0f62e9b859fb29536b5359ddbcc50`, integrated with
`origin/main` `7992d8bbd6366ffa5b81ea703ea4b9c56da80b0d` (emergency egress
containment) before delivery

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
| Emergency Egress | `egress_emergency.get_status()`: mode, transfer/cap/concurrency limits, live admission state and refusal reason, admissions/refusals since restart, accounting trust, misconfiguration |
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
* **Emergency Egress** shows the real containment layer (merged from
  `origin/main`): mode, single-transfer limit, active/peak concurrency,
  in-flight bytes, the daily governed cap when configured, whether new governed
  transfers are allowed or refused and why, admissions/refusals since restart,
  and whether the accounting it evaluates is trusted. A misconfiguration is
  shown as "governed transfers are refused" with its reason.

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

* `tests/test_bandwidth_panel.py` and `tests/test_render_bandwidth_panel.py`
  (25 tests) cover: panel registration and
  the Settings entry point; compact overview; every view under the caption
  ceiling (including pathological detail strings); all categories collapsed;
  one category at a time; Back to the menu; Refresh of only the selected view;
  owner authorization (non-owner rejected, owner dispatched); stale category
  fallback; missing metrics not shown as zero; media payload vs transport never
  summed; HTTP aggregation excluding Telegram; cached policy display;
  emergency containment status (including misconfiguration); traffic-source
  display; and the caption-too-long retry.
* Related regression suites (the panel tests plus `test_egress_attribution`,
  `test_egress_nat_attribution`, `test_egress_emergency`,
  `test_render_bandwidth_service`, `test_render_bandwidth_sources_diagnostic`,
  `test_outbound_bandwidth_governor`, `test_outbound_bandwidth_policy`,
  `test_outbound_transfer_concurrency`, `test_outbound_upload_governance`):
  **318 passed, 2 failed**, both pre-existing environment/date artifacts (see
  §8).
* Full suite: **8,316 passed, 27 skipped, 6 failed** — the same six failures
  present at the base commit.
* `python -m compileall backend tests`: exit 0. `git diff --check`: clean.

## 7. Delivery

The change is delivered as a merge of `origin/main` `7992d8b` into the local
work (no rebase, no force-push, no history rewrite), then pushed to
`origin/main`. The merge commit SHA and the remote verification are recorded in
the session's delivery record.

## 8. Remaining limitations

* The ~500 MB usage is **not attributed and not fixed**; only exposed better.
* The emergency containment layer merged from `origin/main` is reported by the
  panel but was not modified here; its own report is Part 2 below.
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

# Part 2 — Emergency egress containment report (prior delivery, preserved)

# IMPLEMENTATION REPORT — Emergency Egress Containment

**Stage:** Emergency egress containment (post-B1 protective implementation)
**Status:** **Implemented, tested offline, documented; not deployed**
**Date:** 2026-12-01
**Repository:** `Onlyicing1/Telegram-self-bot`
**Branch:** `main`
**Base commit:** `5fa81c366678b622fa2e22c9f1f9f9687af778bb`
**Implementation commit:** recorded in §9
**Canonical investigation:** `INVESTIGATION.md` (replaced in full)

---

## 1. Current bandwidth risk and evidence

- **REPORTED (not re-measured):** the latest Render dashboard snapshot showed
  approximately **143 MB** of monthly outbound bandwidth; Render classifies
  nearly all of it as Service-Initiated/NAT.
- **REPORTED (earlier investigation, not re-measured):** NAT ≈
  `5,559,025,983` bytes (≈99.8 %) versus HTTP ≈9–10 MB (≈0.2 %) in that window.
- **VERIFIED in source:** the application's own attribution is body-only and
  opt-in; the governor ledger counts only governed payload reservations. Neither
  is a measurement of Render's total egress, and the composition of the NAT
  remainder is **UNKNOWN**.
- **VERIFIED in source:** large controllable transfers existed without a
  per-transfer or concurrency ceiling: Deep Save up to 50 MiB per file by
  default (500 MiB DB maximum), albums of up to 10 members, rename
  download→re-upload, voice, AI attachments, OCR/STT provider uploads and
  Storage uploads.
- **Risk:** a burst of a few large transfers could consume a material share of
  the monthly budget before anyone reacts. Waiting a full month for attribution
  was explicitly rejected.

No claim is made that this stage solves the bandwidth problem or that the NAT
remainder is now controlled.

---

## 2. Existing protection mechanisms (reused, not duplicated)

- `backend/services/outbound_bandwidth_service.py`: the single persistent
  ledger (`panel_settings.outbound_bandwidth_state` JSONB), 150,000,000
  bytes/day, 4,000,000,000 bytes/month, the independent 4 GB hard limit, the
  staged 50/60/70/80/90 % policy, the text exemption and fail-closed
  persistence.
- `reserve_outbound_bytes` / `reserve_outbound_bytes_sync`: exact byte
  reservations immediately before transmission, with read → check → write →
  confirm under one process-wide lock.
- `ensure_action_allowed`: central action-class policy evaluated against the
  higher of Render, the governor and the persisted floor (never summed).
- The existing large-transfer lease (`large_transfer_slot`,
  `MAX_CONCURRENT_LARGE_TRANSFERS = 1`, 8 MiB threshold), held by Deep Save and
  rename around reservation and the RPC. Reused, never duplicated or loosened.
- Existing attribution and Render readers: unchanged; no new monitoring request
  or polling loop was added.
- Existing transfer call sites: Deep Save, album, link save, rename, voice, AI
  attachment, OCR, STT, appearance Storage and anti-edit Storage.

No second governor, ledger, scheduler, executor or Telegram client was created.

---

## 3. Emergency containment implemented

New module: `backend/services/egress_emergency.py`.

It adds an **admission layer** only:

1. A hard per-transfer size ceiling.
2. A pre-download check of the existing one-at-a-time large-transfer lease,
   and holding that same lease for paths that do not already acquire it. No
   second slot table or competing bound is created.
3. A stricter daily governed-payload cap evaluated against the SAME persisted
   daily ledger.
4. A preflight monthly hard-limit check.
5. Explicit fail-closed behavior when accounting is unavailable while a cap or
   emergency mode is active.
6. Deterministic refusal codes and a bounded status snapshot for the existing
   Bandwidth Usage panel.

It never reserves bytes, never records bytes and never refunds bytes. Every
transfer still reserves exactly once at the upload boundary, so nothing is
counted twice.

Wired admission points:

- `backend/services/save_service.py`: `execute_save` admits before
  `_deep_save_one`/`_deep_save_album` (covers Save by Link); the single-file and
  album paths re-check the REAL downloaded size before upload.
- `backend/services/retrieve_service.py`: file-name rename admits before
  download from the row's `file_size` and re-checks the downloaded size.
- `backend/telegram_api/media.py`: voice upload.
- `backend/ai/tools/delivery.py`: AI result attachment upload.
- `backend/services/media_service.py`: OCR and STT provider uploads (one
  admission per operation, covering the whole chunk/pass/fallback sequence).
- `backend/services/appearance_service.py`: Storage upload.
- `backend/bot/handlers/misc.py`: Bandwidth Usage panel section.

No Telegram connectivity, update loop, heartbeat, keepalive, supervisor,
scheduler cadence or task semantic was changed.

---

## 4. Exact limits and defaults

`MB` in variable names means MiB (1024 × 1024 bytes).

| Variable | Default | Range | Effective behavior |
|---|---|---|---|
| `EGRESS_EMERGENCY_MODE` | off | boolean spellings only | Enables the emergency ceilings below. |
| `EGRESS_EMERGENCY_MAX_TRANSFER_MB` | 10 | 1–500 | Maximum size of one governed transfer. |
| `EGRESS_EMERGENCY_DAILY_MB` | 64 | 1–150 | Maximum daily governed payload, from the existing ledger. |
| `EGRESS_TRANSFER_MAX_MB` | 0 (off) | 0–500 | Additional normal-mode per-transfer ceiling. |
| `EGRESS_TRANSFER_DAILY_MB` | 0 (off) | 0–150 | Additional normal-mode daily cap. |

Concurrency is not a new variable. The existing large-transfer lease allows one
large transfer (≥ 8 MiB) in flight; this stage reuses it and cannot raise it.

- The tighter of normal/emergency ceilings always wins.
- The existing daily/monthly limits, staged tiers and 4 GB hard limit are
  unchanged and still evaluated first/independently.
- The effective daily cap cannot exceed the existing 150,000,000-byte ledger,
  because the ledger refuses first.
- **10 MiB:** below the 50 MiB Deep Save default, far below the 500 MiB DB
  maximum, sufficient for ordinary photos/voice/short documents.
- **64 MiB/day:** 42.7 % of the existing daily ledger; even sustained for 31
  days it is ≈2.18 GB, leaving headroom below the 4 GB hard limit for
  non-governed traffic. It is a ceiling, not an expected usage figure.
- **One large transfer in flight:** inherited unchanged from the existing
  lease; no per-path limit is altered and the bound cannot be raised by these
  variables.

---

## 5. Protected transfer paths

Every row below also consults the existing lease before a large (≥ 8 MiB)
operation and holds that same lease where its upload path does not already
acquire it.

| Path | Protected before download? | Byte reservation |
|---|---|---|
| Deep Save (single) | Yes — declared size admission; real size re-checked | Yes |
| Deep Save (album) | Yes — total declared size; each member re-checked | Yes, per member |
| Save by Link | Yes — same pipeline | Yes |
| File-name rename | Yes — row size before download; real size re-checked | Yes |
| Voice note | Before upload | Yes |
| AI result attachment | Before upload | Yes |
| OCR provider upload | Before recognition | Yes |
| STT provider upload (chunks/passes/fallback) | Before recognition | Yes, per engine attempt |
| Appearance Storage upload | Before upload | Yes |

Small operations remain permitted when the policy allows them. There is no
blanket media disable.

---

## 6. Essential traffic deliberately preserved

- The existing large-transfer lease: same bound, threshold and semantics.
- Telegram update reception, `NewMessage` handling and callback dispatch.
- Telegram connection lifecycle, reconnect, recovery lock, `RuntimeSupervisor`.
- Heartbeat (30 s), keepalive, failsafe and the profile scheduler.
- Taskloom scheduler cadence, claiming, recovery and answers.
- Helper bot lifecycle and inline control panels.
- The `Menu` command, text messages and AI text requests.
- PostgREST/database behavior and the read-only dashboard API.

Admission is invoked only by payload-transfer operations; it has no code path
that can deny an update, heartbeat, callback, scheduler wake or text response.

---

## 7. Remaining unprotected paths

- Telegram MTProto/NAT traffic, TLS/TCP overhead and un-hooked HTTP: the
  composition is **UNKNOWN** and cannot be selectively throttled without
  risking connectivity.
- Text/JSON request bodies, PostgREST, AI text calls and web responses: not
  admitted (small request payloads; response bytes are ingress).
- Telegram server-side forward retrieval: the bot uploads no media payload.
- Helper panels: text/inline only.
- Anti-edit Storage snapshot: function currently has no call site; its existing
  reservation remains.
- Normal-mode single Deep Save still trusts the declared size for the
  `max_deep_save_mb` check. Emergency mode adds the real-size containment check;
  normal mode does not change that older behavior.
- Provider payloads can exceed the raw input ceiling after base64 expansion
  (Gemini). Admission caps the raw payload; the reservation counts the expanded
  payload. They are intentionally separate.

---

## 8. Tests and validation results

Environment: fresh cloud VM, Python 3.12.3, project requirements installed from
`backend/requirements.txt` into a local `.venv` (not committed). Pytest 9.2.0.

| Check | Result |
|---|---|
| `python -m compileall -q backend tests/test_egress_emergency.py` | exit 0 |
| New `tests/test_egress_emergency.py` | **36 passed** |
| Merged focused suites (new + transfer-concurrency + save/rename/album/panel) | **208 passed** |
| Media/voice/appearance suites (13 files) | **587 passed** |
| Full suite (excluding the pre-existing untracked test file) | **8,319 passed, 6 pre-existing failures, 27 skipped** |
| `git diff --check` | recorded in §9 |

**Pre-existing failures (not regressions).** All six were reproduced on the
base commit `5fa81c3` in a clean worktree:

- `tests/test_database_architecture_doc.py::test_every_migration_file_is_classified_in_the_audit_section`
- `tests/test_database_setup_order.py::test_the_audited_order_is_recorded_in_the_audit_table`
- `tests/test_outbound_bandwidth_policy.py::test_utc_month_rollover_ignores_the_previous_month_floor`
  (date-sensitive: the module derives `MONTH` from the current date while the
  test passes a fixed `datetime(2026, 12, 1)`)
- `tests/test_private_message_db_security.py::test_the_documented_counts_match_the_repository`
- `tests/test_render_bandwidth_sources_diagnostic.py::test_maybe_run_is_bounded_to_six_hours`
- `tests/test_task_scheduler.py::test_recovered_interrupted_occurrence_is_picked_up_by_run_once`

None was modified, skipped or rewritten.

**Collection exclusion:** `tests/test_runtime_session_terminal.py` is a
pre-existing untracked file that imports `TERMINAL_SESSION_MESSAGE` from
`backend.bot.client`; that name does not exist at the base commit. It is
unrelated user work, was preserved untouched, and was excluded from the full run
only because its collection error aborts the suite.

No test was skipped, weakened or rewritten to obtain a green result.

---

## 9. Git commit/push verification

Verified on 2026-12-01 with `git fetch origin` (via the authenticated remote),
`git rev-parse FETCH_HEAD`, `git merge-base --is-ancestor` and a full tree
comparison:

| Item | Value |
|---|---|
| Admission implementation commit | `24ede957f49b5a81bc1b06666d7d5fd93dd2af4f` |
| Merge commit (remote integration) | `761bbda9b52a54520b31903651464b7d01d03b99` |
| Lease-boundary fix commit | `ae62cff08c135154b3fa7ef4fa71a9ba0356af13` |
| Remote `main` after the fix push | `ae62cff08c135154b3fa7ef4fa71a9ba0356af13` |
| Ancestry | `24ede95` and remote `f43de9c` are both ancestors of the fetched remote head (exit 0) |
| Tree match | `git diff --stat HEAD FETCH_HEAD` empty |
| Working tree | only the pre-existing untracked `tests/test_runtime_session_terminal.py` |

A merge was required because `origin/main` advanced with `24d9049` / `a7570cb`
(the large-transfer lease) and `f43de9c` (MTProto transport attribution) while
this work was in progress. The merge combined those changes with the admission
layer and refactored admission to reuse the existing lease. No rebase, no
force-push and no history rewrite was used.

---

## 10. Required Render environment configuration

Default (recommended for the emergency period):

```text
EGRESS_EMERGENCY_MODE=1
EGRESS_EMERGENCY_MAX_TRANSFER_MB=10
EGRESS_EMERGENCY_DAILY_MB=64
```

Do **not** change `EGRESS_TRANSFER_MAX_MB` or `EGRESS_TRANSFER_DAILY_MB` unless a
tighter normal-mode policy is intended; `0` disables each. Concurrency needs no
variable: the existing lease fixes one large transfer in flight.

Keep the existing governor configuration and the 4 GB hard limit unchanged. Do
not paste secrets into these variables; they are plain policy numbers.

To disable emergency mode later:

```text
EGRESS_EMERGENCY_MODE=0
```

The existing concurrency lease remains in force; this layer never loosens it.

---

## 11. Deployment instructions and restart requirements

1. Set the variables in the Render service's Environment settings.
2. Trigger a restart/redeploy. **A restart is required:** the mode is read from
   the process environment and Render does not hot-reload environment variables
   into a running process.
3. Confirm the Bandwidth Usage panel (Settings → Bandwidth Usage) shows
   `Mode: ON`, the expected limits, accounting `trusted`, and
   `New governed transfers: allowed`.
4. Perform one small save/voice/attachment to confirm normal operation, then
   confirm a transfer above the configured ceiling is refused with a
   deterministic reason.
5. Keep the existing heartbeat, scheduler and Telegram configuration untouched.
6. No database migration, SQL or schema change is required.

Rollback: set `EGRESS_EMERGENCY_MODE=0` and restart. The governor, ledger,
reservations and hard limit are unaffected by the switch.

---

## 12. Remaining risks and next action

- **Not solved:** NAT/MTProto/un-hooked traffic remains unattributed and
  uncontrolled. No bandwidth savings are claimed.
- **Policy, not measured optimum:** the defaults are conservative choices; real
  workload data may justify different values.
- **Operational footgun:** an invalid configuration refuses governed transfers
  until fixed and restarted. This is deliberate fail-closed behavior.
- **Single-runtime assumption:** the ledger and the existing large-transfer
  lease are process-local; they are not a distributed lock. The project deploys
  one runtime.
- **Small-but-frequent traffic** is bounded by the daily cap, not by request
  count.
- **Normal-mode Deep Save** still trusts the declared size for its own path
  limit; only emergency mode adds the real-size containment check.

Next action: deploy the emergency configuration, observe the existing panel and
Render's metric for a bounded window, keep attribution enabled, then use that
evidence before changing any default or claiming a reduction. B3/B5 remain
required; this layer is not B4 optimization.

---

## Delivery record

- Admission implementation commit: `24ede957f49b5a81bc1b06666d7d5fd93dd2af4f`
- Merge commit pushed to `origin/main`: `761bbda9b52a54520b31903651464b7d01d03b99`
- Lease-boundary fix commit: `ae62cff08c135154b3fa7ef4fa71a9ba0356af13`
- Remote verification: fetched `main` = `ae62cff`; the implementation and merge
  commits are ancestors (exit 0); the pushed tree matches the local tree.
- This report's delivery record is a docs-only commit after that verification.

---

# Part 3 — Optional-traffic containment controls (this delivery)

**Date:** 2026-12-01

**Status:** implemented and tested locally, **not deployed**. No Render API,
Supabase, Telegram or provider request was issued from this workspace, and no
bandwidth saving is claimed: disabling optional traffic does not explain or fix
the reported ~500 MB.

## 1. What was added

`backend/services/optional_traffic_service.py` is the single control layer.
Each control gates a real optional operation at its own boundary, defaults to
OFF, and fails closed: a missing, malformed or unreadable stored document
resolves to OFF, never to an enabled default.

| Control | Default | Gates (real code path) |
|---|---|---|
| Render panel metrics | OFF | `bandwidth.py::_render_usage` — the Render bandwidth API read the panel issues |
| Render traffic sources | OFF | `main.py` startup read and `heartbeat` → `render_bandwidth_sources_diagnostic.maybe_run_if_enabled`; also still requires `RENDER_BANDWIDTH_SOURCES_DIAGNOSTIC=1` |
| Dashboard data reads | OFF | `/api/saves`, `/api/bio`, `/api/logs` return a bounded `disabled` payload and perform **no** database read |
| Provider catalog requests | OFF | `/api/ai/models`, `/api/ai/models/{provider}`, `/api/ai/test-models` return 503 before any provider HTTP request |
| Appearance preview images | read-only here | state read from the existing `appearance_preview_enabled` setting (OFF by default); switched in the Appearance panel, which performs the panel-replacement work |

Persistence reuses the existing durable `bot_settings` JSON-document store
(`settings_document_state` / `settings_document_write`) under one key,
`optional_traffic_controls`. No new table, column, migration or env variable.
The document is loaded once at startup (`main.main` and
`RuntimeSupervisor.start`) and written through on every toggle, so an ON/OFF
change takes effect immediately without a restart.

## 2. Panel

The Bandwidth panel gained a **Traffic Controls** category (first in the menu)
with one row per control: live ON/OFF state, what it gates, the env requirement
where one exists, and an explicit `Turn ON` / `Turn OFF` action
(`action:bandwidth_toggle:<key>`). The Render, HTTP and Diagnostics categories
also carry their related switch rows, and the overview shows `Optional
traffic: N of 5 controls ON (default OFF)`. Refresh and navigation never write;
only the explicit toggle does. The caption-safe composition and the existing
caption-too-long retry are unchanged.

## 3. Essential traffic explicitly preserved

Not controlled, not gated, not throttled: the Telegram self and helper
sessions, connection maintenance and keepalive, heartbeat, failsafe,
RuntimeSupervisor and its run loop, the update dispatcher, the governor's
ledger/reservation/hard limits, the `egress_emergency` admission layer, and
**the governor's own Render policy measurement**
(`outbound_bandwidth_service.refresh_policy_snapshot`). The policy read is left
ungated deliberately: without it admission fails closed and every governed
upload would be refused, which would break the runtime rather than contain
optional traffic. Only the panel's own Render read is gated.

## 4. Safety assessment

* Disabling any of the four runtime controls cannot stop the bot: none of them
  is on the connection, supervision, heartbeat, dispatcher or admission path.
* The dashboard keeps answering; it returns a small `disabled` payload instead
  of reading the database, so nothing crashes when the control is OFF.
* Provider catalog endpoints are dashboards-triggered diagnostics, not part of
  the chat path; chat providers are untouched.
* Appearance image delivery already had its own OFF-by-default switch, so it is
  shown read-only here rather than duplicated (a bare setting write would skip
  the panel replacement the Appearance switch performs).
* A failed durable write leaves the control OFF and the runtime state
  unchanged, so the panel can never show a state the store does not hold.

## 5. Tests

`tests/test_optional_traffic_control.py` (new) proves: every control defaults
off; missing/unreadable/malformed documents fail closed; an unloaded cache is
OFF; a toggle persists and survives a simulated restart; a failed write changes
nothing; OFF blocks the Render panel read, the six-hourly source diagnostic,
the dashboard database reads and provider catalog requests; ON allows them; the
governor's policy reader stays ungated; the panel shows the live state; the
toggle flips exactly one control; refresh/navigation never enable anything; the
Appearance control is refused here.

Existing rendering suites were updated to enable the optional Render read
explicitly (`test_bandwidth_panel`, `test_render_bandwidth_panel`), the source
diagnostic tests set the control ON where they exercise the fetch, and the two
provider-endpoint tests treat the catalog control as ON.

Results: focused suites `208 passed` (new control suite, both panel suites,
Render service, dashboard font and the four appearance suites); full suite
`8,338 passed, 27 skipped, 6 failed`, where all six failures are the
pre-existing ones recorded in Part 1/Part 2 — no new failure. `compileall`
clean; `git diff --check` clean.

## 6. Limitations

* These controls reduce *optional* request volume; they do not account for the
  ~500 MB and no reduction is measured or claimed.
* `render_sources_diagnostic` still needs its Render environment flag; the
  toggle alone cannot enable it.
* With Supabase unavailable the document lives only in the in-memory fallback,
  so a restart resets every control to OFF (the safe direction).
* Traffic that is inherent to the product — Telegram session traffic, governed
  saves, owner-initiated AI chats, the SPA/static assets and `/health` — is not
  switchable in an emergency panel and was left alone.

---

# Part 4 — Idle Render bandwidth attribution (this delivery, 2026-12-02)

## 1. Status of the root cause

No single root cause is declared. The source and the quoted counters confirm
that application payload cannot equal Render's metric, and they identify the
per-message `list_event_tasks` request as the only unconditional Supabase
request on the incoming-message path. Whether that query (and/or Telegram
update traffic) is the request-rate driver cannot be proven from the old
counters; Part 4 of `INVESTIGATION.md` records the evidence and the exact
next measurement.

## 2. Implemented instrumentation (no new scheduler/client/loop)

`backend/observability/egress_attribution.py`

* `operation_label(name)` — a thread-local, fixed-vocabulary call-site label
  (`task_event_query`, `scheduler_wake`, `scheduler_recovery`,
  `task_repository`, `dashboard_reads`; anything else becomes `other`).
  `_target` uses it only when no per-request override exists.
* `record_telegram_message(out, is_private, is_group, is_channel)` and
  `record_telegram_update(constructor)` — bounded counters keyed only by
  direction/chat class and a sanitized constructor name. `_bump_update`
  caps the key set at `MAX_UPDATE_KEYS` and aggregates the rest to `other`.
* `record_http_method(method)` — GET/POST/PATCH/PUT/DELETE/HEAD/OTHER.
* Five-minute flush (`_emit_locked`) now emits one line per update/method key
  plus `update_count`, `http_requests`, `month_update_count` and
  `month_http_requests` in the totals line. The flush condition includes
  update/method activity, so Telegram carriage is visible even without
  payload bytes; `reset`, idle status and `snapshot` carry the same counters.
  No line contains a chat/user/message id, message text, a URL, a header or a
  payload.

`backend/db/client.py`

* `run_sync_db(..., egress_label="")` and
  `_timed_db_call(fn, args, kwargs, label="")` set the call-site label in
  the worker thread around the synchronous request; no second client or thread
  pool is added.

`backend/ai/database/task_repository.py`

* `SupabaseTaskRepository._run`/`_run_checked` accept a bounded `label` and
  pass it through `run_sync_db`; the unconditional event-task query is
  labelled `task_event_query`, the scheduler's due/retry/hint reads
  `scheduler_wake`, recovery `scheduler_recovery`, and the remaining
  repository calls `task_repository`.

`backend/bot/router.py`

* one additional existing-client `NewMessage` hook counts direction/chat class
  via `record_telegram_message`; the existing `Raw` hook also counts the
  sanitized raw update constructor via `record_telegram_update`. Neither
  reads the message body, media, sender or chat id.

No behavior was changed to improve the graph: the per-message query and all
transfers still run exactly as before. The only additions are offline,
bounded counters on existing boundaries.

## 3. Tests and verification

* `tests/test_egress_attribution.py`: new tests for message direction/chat
  counts, bounded update constructors (an unknown or URL-like value becomes
  `other` and cannot leak into keys), flush+reset of update activity,
  thread-local call-site labels, unknown labels, the per-request override
  precedence, HTTP method counts, and the `run_sync_db` label pass-through.
* `tests/test_task_request_optimizations.py`: the event-task query carries
  `task_event_query` even when no event task exists.
* Focused suites pass; `compileall` and `git diff --check` are clean.
* Full suite: **8,224 passed, 27 skipped, 6 failed**. All six failures are
  the same pre-existing ones recorded in Parts 1–3 (migration-inventory docs,
  DB setup order, private-message DB counts, Render diagnostic, task
  scheduler and the time-dependent outbound month-rollover test); this change
  adds no failure. A live Telegram/Supabase request was not made.

## 4. Remaining limitations

* Measurement remains opt-in (`RENDER_EGRESS_ATTRIBUTION=1`). When it is
  off, no counter is produced and the next measurement cannot be read.
* Application payload and HTTP body lengths are measured; HTTP headers, TLS,
  TCP, DNS and retransmissions are not, so no exact wire-level attribution
  is claimed.
* Supabase requests without an explicit label still read `postgrest`; the
  dashboard and any unknown caller therefore remain distinguishable only as
  that generic label until they are labelled.
* FastAPI/health/SPA response bytes and Telegram updates (beyond the new
  counts and the opt-in framed-MTProto transport counters) are unmeasured.
* The former Appearance image endpoint is removed, so it contributes no
  request or response bytes; it is not re-instrumented.

## 5. Exact next action

Deploy with the flag enabled, wait for at least two five-minute windows, and
compare `update=new_message_in_*`/`update=Update*` with
`label=task_event_query`/`operation_count`, `method=GET` vs writes and the
transport byte counters, as Part 4 §5 of `INVESTIGATION.md` specifies. Do not
change or remove the query, and do not claim a bandwidth reduction, until that
measurement exists.
