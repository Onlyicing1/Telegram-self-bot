# Implementation Report — Editable post-send behavior and per-task model routing

**Date:** 2026-12-09

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), `main`

**Starting HEAD:** `06cb713df188d414ef87102d0b524bb48d7ad362`
(`docs: record the verified Model Tester and Scheduler delivery SHAs`)

**Feature commit:** `45d54516cecc120120015693a3af3ef34f5e3611`
(`06cb713..45d5451` pushed to `origin/main`).

**Status:** implemented and validated offline. **No live Telegram, Render,
Supabase or provider verification was performed.** No SQL was executed, no
live database was modified, and no deployment was made.

This report replaces the previous contents. Earlier delivery reports remain in
Git history; their evidence is untouched.

---

## 1. Existing behavior and the root cause of the edit limitation

The message post-send choice (`Keep Message` / `Delete Instantly` /
`Delete After Delay` with a custom delay) was added by `ec5e390` (`feat: add
Taskloom post-send message behavior`). The stored definition is already
faithful:

- `Keep Message` stores ONE `send_message` action.
- The other two store `send_message` → `delete_message_by_id`, with
  `not_before_seconds` (2 s or the chosen minutes) and two exact `$ref`s to
  action 1's own recorded `message_id` and `chat_id`.
- `draft_from_task` already read both delete modes back into the draft.

The limitation was in the **editor UI**, not in persistence:

- The edit hub (`STEP_EDIT`) showed the saved value only as a text line and
  offered one row — "Edit content" — that happened to contain the three
  buttons one level down. Nothing in the hub named the after-send setting, so
  the setting was not exposed as an editable field of its own.
- No test proved the edit → save → reopen cycle for any of the three
  behaviors. The existing suite proved creation and the edit-hub text only.

**Fix:** the edit hub now shows the persisted value AND has its own
"After-send behavior" row that opens the page which owns the three buttons
(the same page creation uses). The page renders the same controls for
creation and editing, so the two flows cannot drift. Verified by a new
create → edit → switch → save → reopen test for all three behaviors, a
custom-delay change, and a switch back to deletion.

Execution semantics were not touched: the durable relative wait, the parking
on `retry_pending` + `retry_at`, the `$ref` targeting and the exact sent
message are the existing implementation (`task_wizard.py`, `task_contract.py`,
`task_execution.py`, `backend/ai/tools/delete.py`).

---

## 2. Per-task model selection — architecture and persistence

### 2.1 Contract (`backend/ai/task_model_routing.py`, new)

Two modes:

- **Auto** — the existing default routing. Stored as `{}` (or omitted), so an
  untouched task behaves exactly as before and no routing metadata is added.
- **Manual** — one exact primary `(provider, model)`, plus:
  - `fallback` on/off;
  - `fallback_scope`: `same_provider` or `cross_provider`;
  - an ordered `fallbacks` list (max 4), validated entry by entry.

Validation is catalog-backed, never hardcoded:

- Provider names come from the ONE supported-provider registry
  (`discovery._PROVIDERS`), chat-capable only (`dummy` and the web-search
  capability are excluded).
- Model ids come from the EXISTING authoritative catalog: the provider's
  cached discovery models, falling back to the curated offline catalog
  (`model_discovery.fallback_models`), filtered by `is_chat_capable`.
- An unknown provider or model is refused. Nothing is substituted.
- Same-provider scope refuses another provider's model. Fallback entries
  without `fallback` on are refused. Duplicates are removed. Over-long lists
  are refused.

### 2.2 Persistence

The routing is part of the task DEFINITION, beside `ai_instruction`:

- New column `ai_tasks.model_routing jsonb NOT NULL DEFAULT '{}'`
  (migration prepared, **not executed** — see §6).
- `TaskRecord.model_routing` carries it; `_task_from_row` reads it; the
  in-memory repository stores it identically.
- A task with auto routing writes NOTHING (`_task_payload` drops the empty
  value), so no existing write changes shape and the column is only referenced
  when a task actually names a model.
- If the column is missing, create/update fails with an honest `ValueError`
  naming the migration instead of degrading to memory or dropping the value.
- `TaskCandidate` accepts `model_routing`; `None` (key absent) means "the
  caller did not speak about routing", so the natural-language edit path
  never clears a stored preference. `{}` is an explicit "back to Auto".
- `TaskManagementService.update_definition` writes routing only when the
  candidate carries the key. The wizard always carries it, so switching to
  Auto clears it on the existing CAS path.
- Definition edits still never rewrite occurrence snapshots;
  `discard_unstarted_occurrences` and the version check are unchanged.

### 2.3 Routing execution — still only ProviderManager

`ProviderManager.chat()` accepts one OPTIONAL request preference (`routing`).
It is popped before any adapter sees the kwargs, so no provider can be
configured by task data.

- Auto sends no routing at all: the request is byte-for-byte the previous one.
- Manual replaces the candidate pool with the EXACT configured pairs, in
  order. Fallback off leaves only the primary. Same-provider scope keeps only
  that provider's entries. Nothing else from the mesh is eligible — no global
  default, no discovery candidate, no "best" provider.
- Existing retry/cooldown/health logic still owns each attempt; one immediate
  retry of the SAME model is a retry, not a fallback.
- A model that is not registered, unhealthy or cooling down is recorded as
  `skipped` and the NEXT CONFIGURED alternate is tried. If none is left, the
  request fails honestly.
- The response metadata gains a bounded, content-free `routing` record:
  configured pair, actual pair, fallback on/off, scope, whether a fallback
  happened, the reason (a failure CATEGORY, never a provider message), the
  configured fallback list and the attempt order/outcomes.

`TaskExecutionCoordinator` passes the task's routing through the existing
preparator seam (`AIActionPreparator.prepare`, `tools=[]`), and persists the
bounded record:

- occurrence-time preparation puts it in the terminal `result_metadata`;
- prepare-ahead writes it beside the prepared action and the boundary carries
  it into the terminal record;
- a structured `AI_TASK_ROUTING` log line names the same facts.
- A stored routing that no longer validates fails the occurrence with
  `invalid_model_routing` instead of silently using the default model.

No provider is constructed outside the existing factory/manager, no second
router exists, no scheduler/executor/update loop was added, and static
(deterministic) tasks send no routing at all.

---

## 3. Creation and editing match

Both flows render the SAME pages from the same draft:

| Setting | Creation | Editing |
|---|---|---|
| Auto / Manual | Model row in the content page | Model row in the edit hub |
| Provider | provider page | provider page |
| Exact primary model | model page (catalog list) | model page (catalog list) |
| Fallback On / Off | toggle | toggle |
| Fallback scope | toggle | toggle |
| Ordered fallbacks | add / up / down / remove | add / up / down / remove |
| Post-send behavior | three buttons | three buttons + a direct hub row |
| Custom delete delay | input | input |

The edit hub displays the PERSISTED routing (`Auto (default routing)` or
`provider/model · fallback on/off`), and the review screen derives its rows
from the actual candidate. Tests save, close and reopen the editor and assert
the same values return.

---

## 4. Files changed

New:

- `backend/ai/task_model_routing.py` — contract, catalog, validation, labels.
- `supabase/migrations/20261209000000_add_task_model_routing.sql` — prepared
  migration (not executed).
- `tests/test_taskloom_model_routing.py` — 22 tests.
- `tests/test_taskloom_edit_round_trip.py` — 2 tests.

Modified:

- `backend/ai/providers/manager/manager.py` — optional per-request routing,
  exact candidate pool, bounded routing evidence.
- `backend/ai/task_execution.py` — pass routing to preparation, persist the
  evidence, fail closed on invalid stored routing.
- `backend/ai/task_wizard.py` — routing fields, candidate payload, prefill,
  review rows, routing labels and validation.
- `backend/bot/handlers/taskloom.py` — model pages, callbacks, edit-hub rows
  (model + after-send), action-switch reset.
- `backend/ai/task_candidate.py` — accept and validate `model_routing`.
- `backend/ai/task_creation.py` — candidate field and payload.
- `backend/ai/task_management.py` — definition edit writes routing only when
  the candidate names it.
- `backend/ai/database/task_repository.py` — record field, validation, row
  mapping, payload omission for auto, missing-column error.

No Telegram-handler, scheduler, executor or unrelated AI path was changed for
model routing.

---

## 5. Verification

Commands (Python 3.12 virtualenv, repository requirements installed):

```
python -m pytest -q -p no:cacheprovider tests/test_taskloom_model_routing.py \
    tests/test_taskloom_edit_round_trip.py
python -m pytest -q -p no:cacheprovider <focused Taskloom/task/model suites>
python -m pytest -q -p no:cacheprovider            # full suite
python -m py_compile <changed .py files>
git diff --check
```

- New regression files: **24 passed**.
- Focused suites (post-send, wizard, editor UX, input UX, UI, milestone,
  selection, dynamic model fallback, model selection/UI, model tester, task
  request optimizations/efficiency): **316 passed**.
- Full suite on the delivered tree (`45d5451`, clean worktree):
  **8,358 passed, 27 skipped, 5 failed**. All five failures reproduce on the
  untouched base `06cb713` and are unrelated to this change:
  `test_database_architecture_doc` (new migration not yet in the audit table),
  `test_database_setup_order`, `test_private_message_db_security` (documented
  counts), `test_outbound_bandwidth_policy` (November rollover fixture) and
  `test_render_bandwidth_sources_diagnostic` (six-hour bound).
- `py_compile`: exit 0. `git diff --check`: exit 0.

New tests cover: auto default; manual catalog validation; same-provider scope;
fallback-off never switching; same-provider order; cross-provider order;
auto untouched; invalid routing failing safely; repository persist/clear;
edit → save → reopen preserving provider, model, fallback, scope and order;
routing never cleared by an edit that does not mention it; all three post-send
behaviors switched on an existing task; custom delay persisted; exact `$ref`
targeting; relative (never absolute) wait.

---

## 6. Required manual Supabase migration

`supabase/migrations/20261209000000_add_task_model_routing.sql` must be applied
by the owner; this delivery did NOT execute SQL and did NOT change
`DATABASE_ARCHITECTURE.md`.

It adds `ai_tasks.model_routing jsonb NOT NULL DEFAULT '{}'` with an object
CHECK, a column comment and a PostgREST schema reload. Existing rows keep `{}`
(auto), so nothing changes until an owner selects a manual model.

Without the migration, task creation/editing that uses Auto still works
exactly as before; selecting a manual model fails with a clear message that
names the migration.

---

## 7. Delivery

- Feature commit: `45d54516cecc120120015693a3af3ef34f5e3611`.
- Base: `06cb713df188d414ef87102d0b524bb48d7ad362` (the starting
  `origin/main`).
- Push: `06cb713..45d5451  HEAD -> main`; `origin/main` re-fetched at the same
  SHA with an empty diff against the delivered tree.
- The worktree used for the delivery was clean at `45d5451`; the chat's main
  working tree keeps its pre-existing unrelated changes untouched.
- This documentation commit only records the SHAs (a commit cannot contain its
  own SHA); it changes no code.

One known consequence of the mandatory migration: the three migration/doc
inventory tests stay red until the migration is applied and the audit table
in `DATABASE_ARCHITECTURE.md` is updated. That document was deliberately not
modified by this delivery.

Not live verified: Telegram rendering of the new panels, an actual provider
call using a manual task, Supabase storage of a manual routing (the column is
not applied), and Render deployment.
