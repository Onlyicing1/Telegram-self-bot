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
