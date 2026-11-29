# IMPLEMENTATION REPORT — B1 Egress Attribution Investigation

**Stage:** B1 — Egress Attribution Investigation
**Status:** **Investigation completed, implementation not performed**
**Date:** 2026-11-29
**Repository:** `Onlyicing1/Telegram-self-bot`
**Branch:** `main`
**Commit examined:** `050446f379920d8643d01d43a450b4bb0c1b64fe`
**Canonical investigation:** `INVESTIGATION.md` (replaced in full)

---

## 1. Stage objective

Identify and map the actual controllable outbound-egress paths in the current project, determine what existing attribution measures and what it does not, separate request counts from payload/wire bytes, rank contributors only where evidence supports it, and document every unknown — without changing code, instrumentation, configuration, tests, dependencies, scheduling, features or the database.

B1 is explicitly investigation-only. This report records an investigation, not an implementation.

---

## 2. Work performed

1. Verified remote, branch, HEAD (`050446f`), worktree state and the pre-existing untracked test file; fetched the remote and confirmed the examined commit.
2. Read the governing documents (`AGENTS.md`, `ROADMAP.md` B1–B6, current `INVESTIGATION.md`, this report, and the prior bandwidth investigation at `0ae8434`).
3. Traced every outbound path from trigger through handler/service/repository/client to the external endpoint:
   - PostgREST transport, DB client, task scheduler, event dispatcher, answers, AI session/history/usage writes, dashboard API.
   - Telegram self client and helper bot: messages, edits, callbacks, keepalive, profile, media upload/download, albums, rename, voice, forwards.
   - AI provider manager/dispatcher: candidate pool, per-candidate retry, tool rounds, empty retry, prompt budgets, tool-contract serialization, fallback.
   - Media: OCR, STT (chunking/passes/attempts/fallback), TTS, appearance image, anti-edit archive, Storage.
   - Background: scheduler wake, pre-ahead preparation, heartbeat policy refresh, source diagnostic, keepalive, profile, anti-edit.
   - Web: dashboard polling, `/api/*`, guide, appearance image, health.
4. Read the measurement modules line by line and their tests: `egress_attribution`, `outbound_bandwidth_service`, `render_bandwidth_service`, `render_bandwidth_sources_diagnostic`, AI metrics/usage.
5. Separated seven dimensions for each material path: request count, request-body bytes, response-body bytes, upload bytes, download bytes, transport overhead, platform egress. No dimension was collapsed into another.
6. Recorded the repository's historical production observation as **MEASURED (recorded, not re-measured)**: NAT `5,559,025,983` bytes vs HTTP ≈9–10 MB; ≈2,300–2,600 operations/5 min; ≈7–9 KB measured bodies/5 min; 225 points / 368 missing hours; `tier=90` at ≈5.61 GB.
7. Audited every existing counter for meaning, persistence, enablement, failure/retry inclusion, cardinality and omissions.
8. Replaced `INVESTIGATION.md` with the 19-section B1 report and replaced this report.
9. Validated the diff and changed-file scope; committed and pushed only the two documentation files.

No source file, test, dependency, environment variable, SQL asset or runtime setting was modified. No external service was called.

---

## 3. Source-backed findings

### 3.1 Measurement

- **VERIFIED:** `egress_attribution` is disabled unless `RENDER_EGRESS_ATTRIBUTION` is exactly `"1"`; it is absent from `render.yaml`.
- **VERIFIED:** it measures HTTP request **body** `Content-Length`, inbound response bodies as consumed, and Telegram file upload/download payloads. It does **not** measure headers, TLS/TCP, MTProto framing, Telegram control RPCs, helper-bot traffic, Supabase Storage downloads, or web responses served to clients.
- **VERIFIED:** counters are process-local (5-minute and month-to-date dictionaries) and lost on restart/deploy. The governor persists only daily/monthly **reserved payload** totals, not per-category totals.
- **VERIFIED:** the Telegram upload tracker counts the logical file's high-water mark, so bytes re-sent after a restart are **not** counted; the metric is conservative, not wire-accurate.
- **VERIFIED:** the Render aggregate reader provides service-level bandwidth only, with `expected_hours`/`missing_hours`/coverage flags; the source-split diagnostic is opt-in and has a fixed startup window plus a 6-hourly current-month window.
- **VERIFIED:** AI `prompt_chars` excludes the native `tools` array; `ai_usage` stores provider-reported tokens, not bytes.

### 3.2 Paths and bounds

- **VERIFIED:** every new Telegram message event that reaches the handler triggers one `list_event_tasks` PostgREST GET (`MAX_EVENT_TASKS_PER_MESSAGE = 20`). Owner replies add one answer query; non-owner replies do not.
- **VERIFIED:** the task scheduler issues three PostgREST queries per idle wake (≤60 s); policy refresh is about every 5 minutes (1 Render GET + 1–4 PostgREST); keepalive is one Telegram RPC per 60 s; an open dashboard tab issues 3 HTTP/4 PostgREST per 30 s.
- **VERIFIED:** per-file Deep Save limit defaults to 50 MiB and is DB-bounded 1–500 MiB; albums hold up to 10 members; rename downloads and re-uploads; appearance Storage upload is 25 MiB; OCR sends ≤8 MiB (base64 ≈10.7 MiB); STT sends ≤20 MiB per payload with up to 4 chunks, 3 passes, 2 attempts and 3-provider/6-attempt fallback; TTS text ≤1,000 chars.
- **VERIFIED:** the AI tool contract is serialized twice on every request — compact text in the system prompt (source comment: ≈1.9k tokens for the full registry) and the native OpenAI-format array for 58 tools — and both are re-sent on every tool round (≤3), empty retry, and provider/model fallback. The native array's byte size is **UNKNOWN**.
- **VERIFIED:** an anti-edit media snapshot function exists (`store_media_snapshot`) but has **no call site**; the documented media-archiving path is not live.

### 3.3 Ranking

- **MEASURED (historical, not re-measured):** NAT ≈99.8% vs HTTP ≈0.2% of platform points; NAT = `5,559,025,983` bytes.
- **ESTIMATED (arithmetic):** measured application bodies of 7–9 KB/5 min are ≤≈1.4% of that total if sustained; ≥≈98.6% is not explained by measured bodies.
- **CONCLUSION:** no subsystem can be named the largest outbound-byte consumer. The residue includes headers, framing, MTProto and unhooked paths, but its composition is **UNKNOWN**.
- **What can be ranked:** per-operation ceilings (Telegram media > STT media > appearance Storage > text/JSON) and request-count scaling behavior (per message, per wake, per open tab). Neither is a byte ranking.

### 3.4 Corrections to prior documents

- R1's owner-reply gate is present in current `task_answers.py`; the prior “every owner message queries” description does not match current source.
- The independent 4 GB hard limit is present in current `outbound_bandwidth_service.py`; the prior “no effective 4 GB stop” description is obsolete.
- Anti-edit media archiving is not live (no call site).
- The diagnostic cadence is startup + 6-hourly current-month (with a fixed startup forensic window), not only a one-shot fixed window.

---

## 4. Files changed

| File | Change |
|---|---|
| `INVESTIGATION.md` | Replaced in full with the B1 investigation (19 sections + source appendices). |
| `IMPLEMENTATION_REPORT.md` | Replaced in full with this B1 report. |

No other tracked file was modified. The pre-existing untracked `tests/test_runtime_session_terminal.py` was preserved and not staged.

---

## 5. Validation performed

| Check | Result |
|---|---|
| `git diff --check` | Clean (no whitespace errors) |
| Full diff review | Reviewed; only the two documentation files changed |
| `git status` | Only the two docs (before commit) plus the pre-existing untracked test file |
| `ROADMAP.md` untouched | Verified |
| Production code untouched | Verified (no `.py` changes) |
| Tests untouched | Verified |
| Dependencies untouched | Verified |
| Runtime config / env untouched | Verified (no file or environment change) |
| SQL / migrations / `DATABASE_ARCHITECTURE.md` untouched | Verified |
| Fabricated metrics/rankings audit | No invented numbers; every value is source-derived, labelled MEASURED-historical, or labelled ESTIMATED with its formula |
| Uncertainty audit | Unknowns and assumptions are explicit in `INVESTIGATION.md` §14–§15 |

## 6. Validation not performed

- **Tests were not run.** No code changed; B1 is investigation-only. Running tests would create activity without validating a code change.
- **No live measurements were taken.** No Render, Supabase, Telegram or AI-provider call was made; no production telemetry was read. The historical numbers were not re-derived.
- **No deployment, load test, traffic experiment or SQL execution** was performed.
- **No browser/visual check** applies (documentation-only change).

---

## 7. Explicitly untouched areas

- `ROADMAP.md` (B1 status left as-is per instruction).
- `DATABASE_ARCHITECTURE.md` and all migrations/SQL.
- All production source under `backend/`, `src/`, `scripts/`, `supabase/`.
- All tests.
- Dependencies, lockfiles, `requirements*.txt`, `package.json`, `render.yaml`, Docker files.
- Environment variables and runtime configuration.
- Feature behavior, scheduling, polling cadence, task semantics, limits and thresholds.
- No functionality was disabled, restricted, throttled, paused or removed.

---

## 8. Live traffic and production services

**None accessed.** No external request was made by this investigation. No credentials or secrets were read or written. The only production data in the report is the earlier investigation's recorded observation, explicitly labelled as historical and not re-measured.

---

## 9. Git delivery and remote verification

> This section is completed by the follow-up documentation commit after the B1 documents are pushed; it records the delivery commit, the remote `main` HEAD and the ancestry check.

| Item | Value |
|---|---|
| B1 documentation commit | `914e9564959336f44878dc36c8d3a3a15a2c5168` |
| Push result | `050446f..914e956  HEAD -> main` to `https://github.com/Onlyicing1/Telegram-self-bot.git` |
| Remote `main` HEAD after push | `914e9564959336f44878dc36c8d3a3a15a2c5168`, read back with a fresh fetch |
| Ancestry (`B1 commit` is ancestor of remote `main`) | Verified: `git merge-base --is-ancestor 914e956 FETCH_HEAD` exited 0 |
| Remote content contains the B1 documents | Verified: `git show FETCH_HEAD:INVESTIGATION.md` begins with the B1 title; `git show FETCH_HEAD:IMPLEMENTATION_REPORT.md` begins with the B1 report heading |
| Final worktree | Clean for tracked files; only the pre-existing untracked `tests/test_runtime_session_terminal.py` remains |

This table is updated by a follow-up documentation commit that records the verified delivery above; that follow-up is itself pushed and verified, and the remote `main` HEAD at the end of the task is reported in the task completion message.

No rebase, force-push, history rewrite or destructive cleanup was used.

---

## 10. Next stage

**B2 — Egress measurement and attribution instrumentation**, per `ROADMAP.md`, conditional on B1.

B2 should first determine whether the existing counters can be extended rather than duplicated. The minimum justified additions (not implemented here) are:

1. HTTP header/request-line bytes and web server-response bytes.
2. Persisted per-category totals (restart-safe).
3. Trigger/outcome dimensions: interactive/background/scheduled, first/retry/fallback, success/failure.
4. Telegram RPC counts (and MTProto frames only if a stable seam exists), helper traffic, Storage downloads.
5. AI per-attempt breakdown separating compact tools, native tools, history and output.
6. Daily reconciliation against Render with an explicit residual and coverage flags.

B3 (baseline/hotspot identification) cannot produce a trustworthy byte ranking until this exists; it must not substitute request counts for bandwidth.

---

## 11. Reporting integrity

- This is **not** a code implementation and is not presented as one.
- No bandwidth saving is claimed.
- No subsystem is claimed to be the largest egress consumer.
- The project is not claimed to be optimized.
- Every important conclusion in `INVESTIGATION.md` cites a source path/symbol, a test, or an explicitly identified historical measurement.
- The recorded production numbers are marked as recorded, with their provenance and limits; they were not re-measured by B1.
