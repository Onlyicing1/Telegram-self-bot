# Investigation and Implementation: Bio Preparation Attribution and Fallback Routing

Date: 2026-12-17

Repository: `Onlyicing1/Telegram-self-bot`

Inspected baseline:

- Branch: `main`
- HEAD at investigation start: `3fc2958b465d5a8109edd11932945b0d2708cbe2`
- `origin/main` at inspection initially pointed at a stale local ref; actual remote
  `main` later advanced to `90065e05a0b46f45570b5d079d1ab9d7b17ee6f8` while this
  work was in progress (remote commits `377f5d7` shared-pool routing
  diagnostics/tests and `90065e0` Telethon traffic instrumentation). These were
  merged without rebase or force-push.

## A. Bio preparation attribution

### A.1 Confirmed root cause (pre-fix source)

Task #22 reached `AIActionPreparator.prepare`, produced a structurally valid
`bio_set_text` action, and failed in
`validate_prepared_arguments` → `validate_content` → `_check_attribution`
with `category=content_policy_rejected`, `stage=content_policy`,
`violation=attribution_missing`, `attempts=3`.

- `derive_policy(instruction)` deterministically parsed the named source from
  the stored task instruction, but the only attribution requirement enforced
  on generated content was a literal opening `<source>: ` prefix in
  `arguments["text"]`.
- `show_source` defaults to `False`, and the prefix was stripped only after
  validation in `present_calls`. The model therefore had to reproduce a
  prefix that was not displayed, or the content was rejected.
- The failure occurred before `ToolExecutor`, `bio_set_text`,
  `bio_service`, or Telegram profile updates. Provider/routing metadata did
  not carry or validate content attribution; the generated text was never
  persisted in failure records.

### A.2 Implemented fix (verified in source)

- `backend/ai/preparation_policy.py`:
  - Added `PreparationPolicy.trusted_attribution`, populated by
    `derive_policy` only from the deterministic source parsed from the
    trusted stored instruction. No attribution is inferred from generated
    text or provider metadata.
  - Added `_trusted_attribution`: a source-constrained policy with empty
    trusted attribution fails closed with `attribution_missing` and an
    actionable message; a trusted attribution that disagrees with the
    policy source fails with `attribution_mismatch`.
  - Added `_trusted_dialogue` and `render_content`. Unprefixed dialogue is
    accepted under the trusted source. A model-authored opening speaker
    label must still match the full requested source; fabricated/mismatched
    labels fail with `attribution_mismatch`, bare source names or missing
    dialogue fail with `attribution_missing`, and label-without-dialogue
    fails with `empty_content`.
  - `validate_content` keeps all existing content-policy checks (type/garbage,
    language, length, exact-quote fail-closed) but checks language/length on
    the visible form from `render_content`, not on a mandatory raw prefix.
    It still returns the stored text unchanged and never repairs or
    fabricates content.
  - `validate_prepared_arguments` validates trusted attribution before
    content fields and still fails closed when a source-constrained action
    has no content field.
  - `describe()` tells the model that the trusted task contract supplies the
    source and that an opening label is optional but must match if written.
- `backend/ai/task_execution.py`:
  - `present_calls` uses `render_content`: with `show_source=False` a
    matching model-authored label is stripped and unprefixed dialogue is
    unchanged; with `show_source=True` a matching label is kept and an
    omitted label is rendered as `<trusted source>: <dialogue>`.
  - The validated/persisted call is never mutated; presentation happens
    after validation at the execution boundary. Mismatched labels are not
    rewritten in presentation and fail closed upstream.

### A.3 Preserved behavior

- `show_source` default OFF and explicit show/hide parsing are unchanged.
- Existing Bio output semantics are preserved: with display off, the visible
  dialogue is what executes and is measured for language/length; with display
  on, the rendered text (including the source prefix) is measured.
- Exact canonical quote requests still fail closed with
  `unverifiable_exact_quote` because no trusted corpus/verifier exists.
- Regeneration remains bounded to `MAX_PREPARATION_ATTEMPTS`; rejected output
  never executes and failure diagnostics remain content-free.

## B. Fallback configuration and runtime routing

### B.1 Confirmed causes (pre-fix source)

1. `normalize_routing(require_catalog=True)` rejected `fallback=true` with an
   empty `fallbacks` list. The wizard `routing_problem`, `build_candidate`,
   `TaskCandidate.from_untrusted`, `TaskCreationService.create`, and
   `TaskManagementService.update_definition` all share that validator, so
   creating a task or re-saving an existing legacy empty-list task unchanged
   failed unless a manual fallback was added or fallback was disabled.
2. `ProviderManager._routing_eligible` appended the shared Model Testing pool
   based on the global Automatic Fallback setting, without checking the task
   routing's `fallback` flag. A task with fallback disabled could therefore
   still use shared-pool alternatives.

### B.2 Implemented fix and merged runtime contract (verified in source)

- `backend/ai/task_model_routing.py`:
  - Removed only the `require_catalog and fallback and not fallbacks`
    rejection. Empty manual fallback lists are valid; catalog validation,
    order, deduplication, scope rules, bounds, and the rejection of fallback
    entries while fallback is off are unchanged.
  - Stored legacy routes remain readable with `require_catalog=False`.
  - `describe()` reports `shared pool` when fallback is on without manual
    entries.
- `backend/ai/providers/manager/manager.py`:
  - The task-level `fallback` flag controls manual-route alternatives:
    - **Enabled:** primary first, then configured explicit legacy fallbacks
      in stored order, then up to 3 deduped eligible candidates from the
      current shared Model Testing pool. This works with empty or non-empty
      fallback lists and regardless of the global Automatic Fallback switch
      (the established remote `377f5d7` contract).
    - **Disabled:** primary only; no configured or shared alternatives, even
      when global Automatic Fallback is ON. The global switch never overrides
      an explicit task OFF.
  - Auto routing (`model_routing={}`) has no task-level flag and remains
    governed by the global Automatic Fallback setting.
  - `_routing_eligible` applies the task fallback gate at the call site and
    internally, so a disabled route cannot append shared candidates.
  - Explicit configured legacy fallback lists remain executable in stored
    order when task fallback is ON, including when the global pool is off;
    legacy lists are not migrated or deleted.
  - Shared-pool evidence uses the same task gate. Merged remote behavior is
    preserved: bounded shared candidates (`_MAX_SHARED_ROUTING_CANDIDATES =
    3`), distinct skip/exhaustion reasons, content-free routing logs, and
    prepare-ahead routing evidence in mutable
    `result_metadata.model_routing`.
  - Retry, cooldown, quarantine, capability, registration, exclusion, and
    ProviderManager ownership are preserved.
  - The pool remains dynamic runtime state in `ProviderManager`; Model
    Testing feed updates take effect for subsequent executions without
    changing the stored task record.
- `backend/bot/handlers/taskloom.py`:
  - Empty manual fallback list is described as using the shared Model Testing
    pool while fallback is on, and is no longer shown as a blocking
    missing-alternate state.
- `AGENTS.md` updated to match the task-level fallback/shared-pool contract.

### B.3 Team settings and Add Ask from Review

Re-searched the current repository for Team settings, `team_settings`,
Team persistence/models/handlers, Add Ask, and Review integration boundaries.
No implementation, route, handler, schema, or test exists for either flow.
The only matches are unrelated UI label fixtures (`test_history_panel.py`)
and a todo test name. No Team or Add Ask files were changed.

Exact limitation: these flows cannot be updated or verified in this
repository tree. If they exist in another branch or service, that
repository/component must be located and updated to use the same normalized
routing contract (`normalize_routing` accepting empty fallback lists) and
task-level fallback/shared-pool semantics. Legacy Team records cannot be
assessed here because no Team storage/model code exists in this tree.

## C. Regression coverage added or updated

Bio attribution:

- `tests/test_preparation_policy_source.py`: trusted attribution populated
  from Persian/English instructions; unprefixed dialogue accepted; fabricated
  and mismatched speaker labels, short forms, bare source names, and
  label-only content rejected; missing trusted attribution fails closed with
  `attribution_missing`; mismatched trusted attribution fails with
  `attribution_mismatch`.
- `tests/test_bio_source_display.py`: display default OFF accepts unprefixed
  dialogue; missing trusted attribution fails for both `show_source` values;
  mismatched trusted attribution rejected; `show_source=True` renders the
  trusted prefix for unprefixed dialogue while keeping matching labels;
  presentation strips matching labels when hidden and never mutates the
  audit copy.
- `tests/test_preparation_policy_codes.py`,
  `tests/test_preparation_failure_diagnosis.py`,
  `tests/test_task_source_fidelity.py`,
  `tests/test_task_nl_interval_creation.py`: updated old prefix-required
  assertions; verified unprefixed dialogue executes with trusted attribution,
  mismatched/bare content persists distinct policy codes and never executes,
  and bounded regeneration/source-fidelity behavior remains intact.

Fallback configuration/runtime:

- `tests/test_taskloom_model_routing.py`: empty fallback list valid for new
  definitions; wizard accepts and reviews fallback on with shared pool;
  `TaskCreationService.create` and `TaskManagementService.update_definition`
  create and update unchanged tasks with empty fallback lists; legacy
  stored empty-list task draft round-trips unchanged; existing explicit-list
  ordering and wizard edit round-trip tests remain green.
- `tests/test_task_routing_snapshot.py`: empty fallback route is valid for
  new definitions and stays readable; existing snapshot/immutability tests
  remain green.
- `tests/test_automatic_model_fallback.py`: enabled task fallback uses
  dynamic shared pool; pool change updates next execution without changing
  the stored route; task disabled fallback stays primary-only with global
  fallback ON; global fallback OFF with task fallback OFF stays primary-only;
  explicit legacy fallback list still runs when global pool is off; existing
  quarantine, eligibility, and settings tests remain green.
- `tests/test_task_routing_shared_fallback.py` (merged remote suite): manual
  primary → explicit fallback → shared pool ordering and bounds; enabled
  empty-fallback route uses shared pool with Automatic Fallback off;
  distinct skip reasons; model-scoped quarantine; content-free logs;
  prepare-ahead/scheduled execution routing evidence.

## D. Validation results

- Focused suites (preparation policy, Bio display/source fidelity, task
  wizard, taskloom routing, routing snapshot, automatic fallback, routing
  reliability, merged shared fallback suite): **304 passed**.
- `python3 -m compileall -q backend tests`: exit 0.
- `git diff --check`: exit 0.
- Full suite `python3 -m pytest -q`: **8,575 passed, 27 skipped** (188.04s); one unrelated timing-sensitive failure in `tests/test_media_stt_chunking.py::test_a_spent_aggregate_deadline_fails_the_operation` passed on isolated rerun (1 passed).

## E. Remaining limitations and unverified behavior

- **Live Telegram/Render not verified.** No real Telegram client, production
  provider call, Task #22 execution, or Render deployment was run. Tests use
  scripted providers and in-memory repositories. Bio preparation/execution is
  verified at unit/coordinator level, not end-to-end in Telegram.
- **Live model behavior not verified.** Whether the production model omits
  the source label or writes a mismatched label under the new prompt is
  unverified; mismatched labels now fail closed rather than being accepted.
- **Task #22 live row** (stored instruction, routing, provider attempt
  metadata) was not queried from production; its exact failing model output
  remains unknown because generated content is intentionally not logged.
- **Team settings and Add Ask from Review** are absent from this repository;
  no change or compatibility verification was possible.
- **Model Testing pool state** in production was not inspected; dynamic pool
  tests feed the existing runtime feed path directly, not a live discovery
  run.
- **No Supabase SQL/schema, `DATABASE_ARCHITECTURE.md`, secrets, Render
  configuration, deployment, scheduler, executor, ToolRegistry, or
  ToolExecutor authority changes** were made.
- **Remote integration:** remote `main` advanced during delivery with
  `377f5d7` and `90065e0`; this work was merged on top of them without
  rebase, force-push, or history rewrite. Commit/remote verification is
  recorded in the delivery report.
