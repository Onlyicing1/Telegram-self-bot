# IMPLEMENTATION REPORT — Task Model Routing Persistence

## 1. Root causes

### 1.1 Routing configuration was never read or written by the runtime

The live database already had `ai_tasks.model_routing` and
`ai_task_occurrences.model_routing`, but the repository contained no reference
to either column. The chain lost the configuration at four points:

1. `TaskRecord` had no `model_routing` field, so `_task_from_row` dropped the
   value when a task was loaded.
2. `TaskRepository.create_occurrence` inserted only the task id, occurrence
   key, definition version, action snapshot and schedule instant. The
   occurrence therefore received the column default `'{}'`.
3. `AIActionPreparator` called `ProviderManager.chat(messages, tools=[])` with
   no route, so the manager used the process-global candidate pool.
4. Retry and resume had no snapshot to preserve; they reused the already
   empty row.

This is why all 45 newly created occurrences and all 30 Task #22 occurrences
had `model_routing = {}`.

### 1.2 Task #22 fell back outside the owner's configuration

Task #22 selects Gemini / `gemini-3.5-flash`, enables fallback with the
`same provider` scope, and configures no fallback candidate. The observed
`429 RESOURCE_EXHAUSTED` and 30-second operation timeout are provider-side
failures. With no configured candidate, there is no allowed alternative model.

The previous code did not pass the task route at all, so two wrong behaviours
were possible:

- when other providers were registered, the manager's `include_all` safety net
  could silently use one of them, outside the owner's `same provider` scope;
- when none were usable, every attempt repeated the same primary pair until the
  occurrence exhausted its bounded attempts.

The task kept retrying because the scheduler's existing retry contract
(`MAX_ATTEMPTS = 3`) is unchanged and correct for transient failures. The
defect was that the retry never carried the owner's route or an explicit
"no fallback candidate" decision.

No task configuration was changed. No fallback model was invented.

## 2. Delivered behavior

- `backend/ai/task_routing.py` parses and bounds the routing document:
  `{mode, provider, model, fallback: {enabled, scope, candidates}}`.
  It accepts the flat aliases a live row may carry
  (`fallback_enabled`, `fallback_scope`, `fallback_candidates`) and drops an
  unusable candidate instead of replacing it.
- A new occurrence copies `ai_tasks.model_routing` exactly once, at creation.
  A caller may supply an explicit snapshot; otherwise the task value is used.
- `model_routing` is immutable on an occurrence. Claim never writes it, and
  every transition rejects an update that names it. Retry, resume, wait-park,
  question-park and terminal writes keep the original snapshot.
- A historical occurrence with `{}` reads the task row at execution time and
  does NOT write the value back. An occurrence with a non-empty snapshot always
  wins, even after a task edit. No historical row was backfilled.
- `AIActionPreparator` passes the snapshot to
  `ProviderManager.chat(routing=...)`. The manager remains the sole authority
  for eligibility, cooldown, retry and fallback; the snapshot is a constraint.
  The manager never adds an unconfigured provider or model.
- Same-provider scope drops other providers. Duplicate pairs and a fallback
  that repeats the primary are removed, so an already-attempted pair is not
  listed twice in one execution.
- An enabled fallback with an empty candidate list means "primary only". The
  response metadata reports `empty_fallback: true`; the terminal failure says
  `Task routing exhausted`, not that every provider failed. When fallback is
  disabled, configured candidates are preserved in the document but never
  attempted.
- Non-idempotent actions keep their existing contract: an uncertain
  `send_message` is recorded `action_side_effect_uncertain`, the occurrence is
  terminal, and it cannot be claimed again. Routing does not weaken this.

## 3. Files changed

- `backend/ai/task_routing.py` — new bounded routing document, plan, snapshot
  selection and parser.
- `backend/ai/database/task_repository.py` — `TaskRecord.model_routing`,
  `OccurrenceRecord.model_routing`, row/payload normalization, creation-time
  copy, and immutability on transition. Both the Supabase and in-memory
  repositories implement the same rules.
- `backend/ai/task_creation.py` — accepts and validates an optional
  `model_routing` field.
- `backend/ai/task_execution.py` — resolves the occurrence snapshot (with the
  task-row fallback for legacy rows), passes it to preparation and prepare-
  ahead, and keeps old preparator signatures working.
- `backend/ai/providers/manager/manager.py` — optional `routing=` constraint;
  exact candidate order, no global provider safety net, explicit empty-fallback
  metadata, and a task-route failure message.
- `supabase/migrations/20261210100016_add_task_model_routing.sql` — repository
  reconciliation for `ai_tasks.model_routing`.
- `supabase/migrations/20261210100017_add_occurrence_model_routing.sql` — the
  applied remote version, recorded idempotently.
- `DATABASE_ARCHITECTURE.md` — §15/§16 column documentation, §16.2 snapshot
  rules, and the §31.1 post-reconciliation migration inventory.
- `tests/test_task_model_routing.py` — 19 focused regression tests.
- `tests/test_database_architecture_doc.py`,
  `tests/test_database_setup_order.py`,
  `tests/test_private_message_db_security.py` — migration-count assertions
  updated from the stale 43/42 to the actual 46 (44 schema migrations plus two
  separately applied privilege-hardening migrations). The count test already
  failed before this change because the repository held 44 files while the
  assertion said 43.

## 4. Migration reconciliation

| Item | State |
|---|---|
| `ai_task_occurrences.model_routing` | Live: `jsonb NOT NULL DEFAULT '{}'::jsonb` with `jsonb_typeof(...) = 'object'`. Remote migration version `20261210100017` (`add_occurrence_model_routing`). PostgREST schema cache reloaded. Repository file matches the version and is idempotent. |
| `ai_tasks.model_routing` | Live column reported by the owner. The exact remote migration version is absent from the repository history and was not invented. `20261210100016_add_task_model_routing.sql` is a forward-only repository reconciliation; it is idempotent and was NOT applied from this workspace. |
| Historical migrations | Not rewritten. |
| Supabase migration history | Not edited. No `migration repair` and no `db push` was run. |
| Additional schema changes | None. The live database was not modified. |

A fresh manual setup that pastes only §31.3 must run the five
post-reconciliation additive migrations listed in §31.1 afterwards.

## 5. Test results

Focused routing suite:

```text
tests/test_task_model_routing.py
19 passed
```

Task System and Taskloom suites:

```text
tests/test_task_model_routing.py tests/test_task*.py tests/test_taskloom*.py
1128 passed, 1 failed
```

The single failure is the known pre-existing scheduler test:

```text
tests/test_task_scheduler.py::test_recovered_interrupted_occurrence_is_picked_up_by_run_once
Task 1 was not scheduled: interval advancement exceeded bound
```

It is unchanged by this delivery and was already failing before it.

Full suite:

```text
.venv/bin/python -m pytest -q --ignore=tests/test_runtime_session_terminal.py
8346 passed, 27 skipped, 3 failed
```

The three failures are unrelated to this change and reproduce on the changed
files' untouched modules:

```text
tests/test_outbound_bandwidth_policy.py::test_utc_month_rollover_ignores_the_previous_month_floor
tests/test_render_bandwidth_sources_diagnostic.py::test_maybe_run_is_bounded_to_six_hours
tests/test_task_scheduler.py::test_recovered_interrupted_occurrence_is_picked_up_by_run_once
```

The untracked `tests/test_runtime_session_terminal.py` cannot be collected: it
imports `TERMINAL_SESSION_MESSAGE` from `backend.bot.client`, which does not
define that symbol. It is a pre-existing untracked file, was not part of this
change, and was not added.

Static checks:

```text
python3 -m compileall -q backend        passed
git diff --check                        passed
```

## 6. Not verified from this workspace

- No live Supabase read or write was performed. The live column state and the
  migration version above come from the owner's evidence, not from a query made
  here.
- No live provider request was made and Task #22 was not triggered. Whether
  Gemini stops returning 429 and whether Task #22 recovers requires runtime
  verification after deployment. This report does not claim that recovery.
- The occurrence migration was not reapplied; it is already recorded remotely.
- No Render setting, environment variable, deployment configuration or service
  restart was changed.
- The Glass UI was not exercised, because this change has no UI surface.

## 7. Delivery

The implementation, migrations, documentation and tests are committed in one
commit on `main`. The commit hash, remote ancestry and clean worktree are
verified after the push and reported in the delivery message.
