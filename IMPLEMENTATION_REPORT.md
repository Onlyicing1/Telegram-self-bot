# Implementation Report — Bio Attribution Preparation and Fallback Routing Configuration

**Date:** 2026-12-17

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), branch `main`

**Baseline HEAD:** `3fc2958b465d5a8109edd11932945b0d2708cbe2`

**Remote integration:** remote `main` advanced to `90065e05a0b46f45570b5d079d1ab9d7b17ee6f8` while this work was in progress (commits `377f5d7` shared-pool routing diagnostics/tests and `90065e0` Telethon stream traffic instrumentation). Both were merged without rebase or force-push; the Telethon instrumentation and routing diagnostics/tests are preserved.

**Status:** implemented, tested, and documented for the two scoped fixes. No Supabase SQL/schema change, migration, `DATABASE_ARCHITECTURE.md` change, secret, Render setting, deployment, scheduler, executor, ToolRegistry, or ToolExecutor authority change was made. Live Telegram/Render behavior is not claimed as verified here.

---

## 1. Bio attribution preparation

### Root cause

`AIActionPreparator.prepare` generated a `bio_set_text` action, but
`validate_prepared_arguments` → `validate_content` → `_check_attribution`
required the model's raw `arguments["text"]` to literally start with the
source name and separator. `show_source` defaults to `False`, and the prefix
was stripped only after validation, so valid `bio_set_text` content without
the literal prefix failed as `attribution_missing` after three bounded
attempts. Execution never reached `ToolExecutor` or the Bio/Telegram layer.

### Exact fix

- `backend/ai/preparation_policy.py`
  - Added `PreparationPolicy.trusted_attribution`, populated by
    `derive_policy` only from the named source deterministically parsed from
    the trusted stored task instruction. No attribution is inferred from
    generated text or provider metadata.
  - `_trusted_attribution` fails closed when a source-constrained policy has
    no trusted attribution (`attribution_missing`, actionable message) or
    when trusted attribution disagrees with the policy source
    (`attribution_mismatch`).
  - `_trusted_dialogue` and `render_content` accept unprefixed dialogue under
    the trusted source. A model-authored opening speaker label must still
    match the full requested source; fabricated/mismatched labels fail
    `attribution_mismatch`, a bare source name fails `attribution_missing`,
    and label-without-dialogue fails `empty_content`.
  - `validate_content` keeps type/garbage, language, length, and exact-quote
    fail-closed checks, but evaluates language/length on the owner-visible
    form from `render_content`. It returns stored text unchanged and never
    fabricates, repairs, or truncates content.
  - `validate_prepared_arguments` validates trusted attribution before
    content fields and still fails closed when no content field exists.
  - `describe()` states that the trusted task contract supplies attribution,
    that an opening label is optional, and that any label must match.
- `backend/ai/task_execution.py`
  - `present_calls` uses `render_content`: when `show_source=False`, a
    matching model-authored label is stripped and unprefixed dialogue stays
    unchanged; when `show_source=True`, a matching label is kept and a missing
    label is rendered from the trusted source as `<source>: <dialogue>`.
  - Presentation happens after validation at the execution boundary and
    never mutates the validated/persisted action. Mismatched labels are not
    rewritten in presentation; validation rejects them upstream.

### Preserved behavior

- Display defaults to OFF; explicit show/hide parsing is unchanged.
- Hidden-source language/length checks apply to the visible dialogue;
  shown-source checks apply to the rendered text including the prefix.
- Exact canonical quote requests still fail closed
  (`unverifiable_exact_quote`).
- Bounded regeneration, content-free failure diagnostics, and the single
  `ToolExecutor` execution path are unchanged.

---

## 2. Fallback configuration and runtime routing

### Root causes

1. `normalize_routing(require_catalog=True)` rejected `fallback=true` with an
   empty manual `fallbacks` list. Wizard validation, candidate construction,
   `TaskCandidate.from_untrusted`, `TaskCreationService.create`, and
   `TaskManagementService.update_definition` all share that validator, so
   creating a task or re-saving a legacy empty-list task unchanged failed.
2. `ProviderManager._routing_eligible` appended the shared Model Testing pool
   based on the global Automatic Fallback setting without honoring the task
   route's `fallback` flag. A task with fallback disabled could still use
   shared-pool alternatives when the global setting was on.

### Exact fix and merged runtime behavior

- `backend/ai/task_model_routing.py`
  - Removed only the `require_catalog and fallback and not fallbacks`
    rejection. Empty fallback lists are valid; catalog validation, bounds,
    deduplication, ordering, scope checks, and the rule that fallback entries
    require fallback on are preserved.
  - Stored legacy records continue to load structurally with
    `require_catalog=False`; no migration or rewrite is performed.
  - `describe()` shows `shared pool` for fallback on with no manual entries.
- `backend/ai/providers/manager/manager.py`
  - The task-level `fallback` flag now controls manual-route alternatives:
    - **Enabled:** primary first, then configured explicit legacy fallbacks
      in stored order, then up to 3 deduped eligible candidates from the
      current shared Model Testing pool. This applies with an empty or
      non-empty fallback list and regardless of the global Automatic Fallback
      switch (matching remote `377f5d7` behavior and tests).
    - **Disabled:** primary only; no configured or shared fallback
      alternatives, even when the global Automatic Fallback setting is ON.
      The global setting never silently overrides an explicit task OFF.
  - Auto routing (`model_routing={}`) has no task-level flag and remains
    governed by the global Automatic Fallback setting.
  - `_routing_eligible` applies the task fallback gate both at the call site
    and internally so a disabled route cannot append shared candidates.
  - Shared-pool evidence uses the same task gate. The merged remote additions
    are preserved: bounded shared candidates (`_MAX_SHARED_ROUTING_CANDIDATES
    = 3`), distinct skip/exhaustion reasons, content-free
    `TASK_MODEL_ROUTING_POOL` / `TASK_MODEL_ROUTING_CANDIDATE` logs, and
    prepare-ahead routing evidence in mutable `result_metadata.model_routing`.
  - Explicit configured legacy fallback lists remain executable in stored
    order and are not migrated or deleted.
  - Retry, cooldown, quarantine, provider eligibility, capability/exclusion
    checks, and ProviderManager ownership are preserved.
  - The shared pool remains dynamic runtime state; Model Testing updates
    affect subsequent executions without changing stored task records.
- `backend/bot/handlers/taskloom.py`
  - Empty manual fallback state is described as using the shared Model
    Testing pool while fallback is on instead of showing a blocking
    missing-alternate message.
- `AGENTS.md` updated to match the task-level fallback/shared-pool contract.

---

## 3. Team settings and Add Ask from Review

A fresh repository-wide search found no implementation, handler, model,
persistence, or test for Team settings or Add Ask from Review. The only
matches were unrelated history-panel fixture names and an unrelated todo test
name. No files were invented or changed for these flows.

**Exact limitation:** these flows are absent from this repository tree, so
their contract could not be updated or verified. If they exist on another
branch or service, that component must be located and updated to use the same
`normalize_routing` empty-fallback contract and task-level
fallback/shared-pool semantics. Legacy Team-record compatibility cannot be
assessed here because no Team storage/model code exists in this tree.

---

## 4. Files changed

| File | Change |
|---|---|
| `backend/ai/preparation_policy.py` | Trusted source attribution field/data path, strict mismatch/missing validation, trusted rendering for show/hide and language/length checks, updated prompt description. |
| `backend/ai/task_execution.py` | Presentation uses trusted `render_content` for hidden/shown source while preserving audit copy and fail-closed validation; merged remote prepare-ahead `result_metadata` routing evidence preserved. |
| `backend/ai/task_model_routing.py` | Allow fallback on with empty manual fallback list; describe shared pool; preserve all other routing validation and legacy reads. |
| `backend/ai/providers/manager/manager.py` | Task-level fallback gate for shared-pool eligibility/evidence (disabled stays primary-only even when global is ON); preserved merged bounded shared candidates, skip/exhaustion diagnostics, logging, and existing retry/health/legacy-list behavior. |
| `backend/bot/handlers/taskloom.py` | Clarify empty manual fallback state uses shared Model Testing pool while fallback is on. |
| `AGENTS.md` | Document task-level fallback control and shared-pool semantics (merged remote guidance corrected for task-off behavior). |
| `tests/test_preparation_policy_source.py` | Trusted attribution acceptance, missing/mismatched trusted attribution fail-closed tests, fabricated-label rejection tests. |
| `tests/test_bio_source_display.py` | Show_source on/off, trusted prefix rendering, hidden stripping, missing/mismatched attribution, audit-copy preservation tests. |
| `tests/test_preparation_policy_codes.py` | Missing trusted attribution vs fabricated/mismatched code coverage. |
| `tests/test_preparation_failure_diagnosis.py` | Unprefixed trusted dialogue executes; mismatched/bare content rejected with distinct codes. |
| `tests/test_task_source_fidelity.py` | Boundary tests updated for trusted unprefixed dialogue and mismatched speaker rejection. |
| `tests/test_task_nl_interval_creation.py` | Source fidelity updated for trusted unprefixed dialogue. |
| `tests/test_taskloom_model_routing.py` | Empty fallback list validation, wizard, creation, unchanged editing, legacy draft round-trip tests. |
| `tests/test_task_routing_snapshot.py` | Empty fallback route valid for new definitions and readable legacy records. |
| `tests/test_automatic_model_fallback.py` | Task enabled/disabled runtime routing, global interaction, dynamic pool update, legacy explicit-list tests. |
| `tests/test_task_routing_shared_fallback.py` | **Merged remote tests.** Shared-pool order/bounds, skip reasons, logs, prepare-ahead/scheduled evidence. |
| `backend/runtime/telethon_traffic.py`, `tests/test_telethon_traffic.py` | **Merged remote change only.** Telethon stream-boundary traffic instrumentation. |
| `INVESTIGATION.md` | Updated investigation findings and implementation record. |
| `IMPLEMENTATION_REPORT.md` | This report. |

No SQL, schema, `DATABASE_ARCHITECTURE.md`, secrets, Render/deployment, or
unrelated files were changed.

---

## 5. Commands and exact results

| Check | Result |
|---|---|
| Focused tests (both issues plus merged shared-fallback suite) | **304 passed** |
| `python3 -m compileall -q backend tests` | exit 0 |
| `git diff --check` | exit 0 |
| Full suite `python3 -m pytest -q` | **8,575 passed, 27 skipped** (188.04s); one unrelated timing-sensitive failure in `test_media_stt_chunking.py::test_a_spent_aggregate_deadline_fails_the_operation` passed on isolated rerun (1 passed) |

No dependency, frontend build, environment, Render, or Supabase change was
needed.

---

## 6. Known limits and unverified behavior

- **No live Telegram execution evidence.** The Bio path was verified with
  scripted providers and coordinator/unit tests only; Task #22 was not run in
  production and Bio end-to-end behavior is not claimed as verified.
- **No live provider/model behavior verified.** Whether the production model
  omits or fabricates a speaker label under the updated prompt was not
  observed live; fabricated/mismatched labels fail closed by design.
- **Task #22 live data not inspected.** Stored instruction/routing and
  provider attempt metadata were not queried from production; generated
  content is intentionally never logged.
- **Telegram UI not opened interactively.** Taskloom/model panel changes are
  covered by handler-level tests only.
- **Model Testing pool state in production not inspected.** Dynamic pool
  tests exercise the existing runtime candidate-feed path, not a live
  discovery run.
- **Team settings and Add Ask from Review absent.** No implementation or
  compatibility check was possible in this tree.
- **Remote integration:** remote `main` had advanced through `90065e0`; the
  merge preserves those changes without rebasing or force-pushing. Commit and
  remote verification are recorded in the final delivery report.

---

## 7. Preserved reference example (latency instrumentation)

This line is kept because `tests/test_ai_latency_instrumentation.py` parses it
from this report to check the documented arithmetic:

```
AI_LATENCY_TRACE id=9f3a1c7d2e40 outcome=success total_ms=1619.8 stage_count=11 dropped=0 skipped=0 provider=gemini model=gemini-2.5-flash provider_calls=2 provider_retries=0 tool_calls=0 db_calls=6 db_ms=48.2 stages=telegram_update:1.8:ok,semaphore_wait:0.3:ok,config_load:12.4:ok,telegram_context:41.6:ok(messages=10),ai_history_restore:26.7:ok(depth=1,count=50),context_build:1.2:ok(depth=1),prompt_build:8.9:ok(depth=1),provider_request:1498.3:ok(depth=1,attempt=1,call=primary),conversation_update:0.6:ok(depth=1),ai_engine:1536.9:ok,telegram_delivery:26.8:ok(chunks=1)
```
