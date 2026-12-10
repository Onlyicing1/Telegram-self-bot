# Implementation Report — Occurrence Model-Routing Persistence

**Date:** 2026-12-10

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), `main`

**Starting HEAD:** `bb6dde7105bdf338c13d88bb0bf6870528120f14`

**Status:** implemented and validated offline. The live database was not
queried or modified, no live provider call was made, and Task #22 was not
triggered. Live recovery remains unverified.

---

## 1. Root causes

### 1.1 The runtime never wrote the occurrence snapshot

The live project already had `ai_tasks.model_routing` and
`ai_task_occurrences.model_routing`. Upstream had added per-task routing
(`20261209000000_add_task_model_routing.sql`,
`backend/ai/task_model_routing.py`) and read the TASK's routing at execution
time, but no code copied it into the occurrence:

1. `OccurrenceRecord` had no `model_routing` field, so a row read never exposed
   the column.
2. `TaskRepository.create_occurrence` inserted only the task id, occurrence
   key, definition version, action snapshot and schedule instant. The
   occurrence therefore took the column default `'{}'`.
3. Execution called `self._task_routing(task)`, which re-read the CURRENT task
   row. An occurrence therefore had no durable route of its own: a task edit
   changed what a retry or a later execution of an existing occurrence used.
4. There was no rejection of a write that named `model_routing`, so nothing
   enforced the snapshot as history.

This is why all 45 newly created occurrences and all 30 Task #22 occurrences
had `model_routing = {}` even though the task had a manual Gemini route.

### 1.2 Task #22 and the empty fallback list

Task #22 selects Gemini / `gemini-3.5-flash`, enables fallback with the
`same provider` scope, and configures no fallback model. The observed
`429 RESOURCE_EXHAUSTED` and 30-second operation timeout are provider-side
failures. With no configured alternate, the only allowed attempt is the
primary pair.

The router already refuses to invent an unconfigured model, and it excludes a
pair already attempted in the same execution
(`attempted_in_this_execution`). The defect was persistence, not selection:
the occurrence did not carry the owner's route, so there was no immutable
record of "primary only" for a retry or a later execution to honour.

No task configuration was changed. No fallback model was invented.

## 2. Delivered behavior

- `ai_tasks.model_routing` remains the definition. The contract and its
  catalog validation stay in `backend/ai/task_model_routing.py`:
  `{mode, provider, model, fallback, fallback_scope, fallbacks}`; `{}` means
  auto.
- A new occurrence copies that value ONCE at creation. A caller may supply an
  explicit snapshot; otherwise the task value is used.
- `model_routing` is immutable on an occurrence. Claim never writes it, and
  every transition rejects an update that names it. Retry, resume, wait-park,
  question-park and terminal writes keep the original snapshot.
- A historical occurrence with `{}` reads the task row at execution time and
  does NOT write the value back. An occurrence with a non-empty snapshot always
  wins, even after a task edit. No historical row was backfilled.
- Execution passes the resolved route to `ProviderManager.chat(routing=...)`.
  The manager remains the sole authority for eligibility, cooldown, retry and
  fallback. It uses only the configured pairs, reports the exact
  `configured_fallbacks` list (empty when none exist), and records
  `fallback_occurred: false` when the primary alone served or failed.
- A pair already attempted in the same execution is skipped and recorded as
  `attempted_in_this_execution`; it is never asked twice.
- Non-idempotent actions keep their existing contract: an uncertain
  `send_message` is recorded `action_side_effect_uncertain`, the occurrence is
  terminal, and it cannot be claimed again.

## 3. Files changed

- `backend/ai/database/task_repository.py` — `OccurrenceRecord.model_routing`,
  row parsing, creation-time copy in both repositories, and immutability on
  transition.
- `backend/ai/task_execution.py` — `_task_routing(occurrence, task)` prefers
  the occurrence snapshot and falls back to the task row only for a legacy
  empty snapshot. Both the occurrence-time and prepare-ahead paths use it.
- `supabase/migrations/20261210100017_add_occurrence_model_routing.sql` — the
  applied remote version `20261210100017` (`add_occurrence_model_routing`),
  recorded idempotently with the object CHECK, column comment and PostgREST
  reload.
- `DATABASE_ARCHITECTURE.md` — §15/§16 column documentation, §16.2 snapshot
  rules, and the §31.1 post-reconciliation migration inventory.
- `tests/test_task_routing_snapshot.py` — 14 focused regression tests.
- `tests/test_database_architecture_doc.py`,
  `tests/test_database_setup_order.py`,
  `tests/test_private_message_db_security.py` — migration-count assertions
  aligned with the repository's actual 46 files (44 schema migrations plus two
  separately applied privilege-hardening migrations). The old 43/42 values
  were already stale before this change.

The per-task routing implementation delivered upstream is kept as the single
contract. The locally drafted duplicate routing module was discarded during the
merge; there is no second router.

## 4. Migration reconciliation

| Item | State |
|---|---|
| `ai_task_occurrences.model_routing` | Live: `jsonb NOT NULL DEFAULT '{}'::jsonb` with `jsonb_typeof(...) = 'object'`. Remote version `20261210100017` (`add_occurrence_model_routing`). PostgREST schema cache reloaded. Repository file matches the version and is idempotent. |
| `ai_tasks.model_routing` | Live column reported by the owner. Repository file `20261209000000_add_task_model_routing.sql` is additive and idempotent; the exact remote migration version is not recorded in the repository history and was not invented. |
| Historical migrations | Not rewritten. |
| Supabase migration history | Not edited. No `migration repair` and no `db push` was run. |
| Additional schema changes | None. The live database was not modified. |

## 5. Test results

Focused routing suites:

```text
tests/test_task_routing_snapshot.py
14 passed

tests/test_task_routing_snapshot.py tests/test_task_model_routing.py
tests/test_taskloom_model_routing.py tests/test_taskloom_model_selector_catalog.py
57 passed
```

Task System and Taskloom suites:

```text
tests/test_task*.py tests/test_taskloom*.py
1169 passed
```

Full suite:

```text
python -m pytest -q --ignore=tests/test_runtime_session_terminal.py
8396 passed, 27 skipped, 2 failed
```

The two failures are unrelated to this change and reproduce on untouched
modules:

```text
tests/test_outbound_bandwidth_policy.py::test_utc_month_rollover_ignores_the_previous_month_floor
tests/test_render_bandwidth_sources_diagnostic.py::test_maybe_run_is_bounded_to_six_hours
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
- The Telegram UI was not exercised, because this change has no UI surface.

## 7. Delivery

The snapshot implementation, migration record, documentation and tests are
committed on `main`, merged with the upstream per-task routing delivery. The
commit hash, remote ancestry and clean worktree are verified after the push and
reported in the delivery message.
