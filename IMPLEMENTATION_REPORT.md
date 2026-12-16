# Implementation Report — Task #22 Manual Routing Shared Fallback

**Date:** 2026-12-16

**Repository:** `Onlyicing1/Telegram-self-bot` (LifeOS), branch `main`

**Starting local HEAD:** `9d013cbeee29850d683500822ff7f3eebe09f0fd` (fast-forwarded to remote `main` at `3fc2958b465d5a8109edd11932945b0d2708cbe2` before changes)

**Status:** implemented, tested and documented OFFLINE. No live Supabase, Telegram, Render or provider request was made. No deployment, schema change or production configuration change was performed. Live Task #22 recovery is not claimed.

---

## 1. Verified root cause and discrepancy with the handoff

The handoff described `_routing_eligible()` as replacing the automatic pool with only the task-configured pairs. The current `origin/main` at `3fc2958` already contained `e92c144` ("feat: add shared automatic model fallback and recovery"), which had partially superseded that state:

- `_routing_eligible()` already appended `_automatic_fallback_pairs()` after configured pairs.
- The health tracker already had per-model `(provider, model)` streaks and quarantine, and `_apply_failure()` already applied model-scoped cooldowns for model-scoped 429/transient evidence.
- However, the shared pool was gated by the global `fallback_settings` `enabled` flag only (`auto_fallback=auto_fallback_enabled`). A manual route with `fallback=true` and `fallbacks=[]` stopped using the shared pool whenever Automatic Fallback was off, contradicting the manual-routing requirement.
- No earlier lost worktree, branch, stash or `tests/test_task_routing_shared_fallback.py` existed. The previous session's uncommitted catalog-mismatch changes duplicated the delivered `7b5f80c`; they were backed up to `/tmp/wip-backup/` and left in a recoverable stash (`WIP previous session: Task #22 catalog mismatch (duplicates origin 7b5f80c)`) instead of being mixed into this delivery.
- `TASK_MODEL_ROUTING_CANDIDATE` and `TASK_MODEL_ROUTING_POOL` logs did not exist.
- Provider-level skips conflated `disabled`, `quarantined` and `unhealthy` into `cooling_down` in the manual routing matrix, and there was no bounded exhaustion-reason summary.
- Prepare-ahead persistence passed `self._routing_metadata(evidence)` as a top-level `model_routing=` keyword to `transition_occurrence()`. That field is immutable, so the call raised `ValueError` and the broad `except` returned `prepared` without persisting the prepared action or routing evidence whenever the routing had evidence (manual routes). The evidence must go into mutable `result_metadata`.
- `health.py` needed no change in this delivery: the existing per-model state machine already solved the model-scoped quarantine requirement against the current codebase.

So the core candidate-order behavior was partially present through the automatic-fallback feature, but the manual-route contract, prepare-ahead evidence, diagnostics and tests were not delivered.

## 2. Changes made

- `backend/ai/providers/manager/manager.py`
  - Manual routes with `fallback=true` now always append the shared Model Testing `AVAILABLE` pool after configured primary/fallback pairs, even with `fallbacks=[]` and even when the global Automatic Fallback setting is off. Manual `fallback=false` routes keep the existing behavior (shared pool only while Automatic Fallback is on).
  - Manual candidate order remains: configured primary, configured explicit fallbacks in order, then deduped shared tested pairs ordered by the primary provider first.
  - Shared candidates are bounded: at most `_MAX_SHARED_ROUTING_CANDIDATES = 3` eligible shared pairs are appended per request.
  - Centralised candidate eligibility in `_skip_reason_token()` / manual `_candidate_reason()`: provider capability, manual provider enablement, missing credentials, provider/model health, per-pair cooldown/quarantine, model tool incompatibility, tool capability, provider allowlist/registration, and execution-scoped `attempted_candidates`.
  - Distinct skip tokens now distinguish `disabled`, `credentials_missing`, `unhealthy`, `cooling_down`, `quarantined`, `capability=no_tool_calls`, `model=<id>:tool_incompatible`, `model=<id>:unavailable`, `not_registered`, and `attempted_in_this_execution`.
  - Added bounded, content-free logs `TASK_MODEL_ROUTING_CANDIDATE` (provider/model/source/decision/reason) and `TASK_MODEL_ROUTING_POOL` (counts/status, plus `truncated=1` when the shared cap is reached). Provider/model ids are truncated; prompts, content, credentials and API keys are never logged.
  - Added `exhaustion_reasons` (distinct bounded skipped reasons, max 8) to both the early unavailable response and the terminal `_fallback` response; extended `_manual_failure_reason()` to return the specific configured-pair reason when applicable.
- `backend/ai/task_execution.py`
  - Prepare-ahead now stores the bounded routing record in mutable `result_metadata.model_routing` merged with any existing result metadata, alongside `preparation_metadata` (the prepared action). It no longer writes the immutable top-level `model_routing` snapshot. The occurrence snapshot is unchanged.
- `tests/test_task_routing_shared_fallback.py` (**new**, 11 tests)
  - Manual primary → explicit fallback → shared pool ordering and bounded attempts.
  - Empty task fallback list still uses the shared pool when Automatic Fallback is off; manual `fallback=false` remains primary-only when off.
  - Disabled provider, missing credentials, unhealthy provider, provider cooldown/quarantine, model cooldown/quarantine, provider tool capability and model tool incompatibility are skipped with distinct reasons.
  - Model-scoped quarantine leaves the provider healthy and sibling models eligible.
  - Already-attempted shared candidates are excluded.
  - Bounded shared attempts and content-free logs (no prompt text or API key in logs).
  - Prepare-ahead persists prepared action and routing evidence in `result_metadata` and stays idempotent.
  - Scheduled wake executes once through the shared fallback, advances the next boundary, prepares it ahead, and does not execute duplicate wakes.
- `AGENTS.md`
  - Updated the shared-fallback section to document the manual-route shared pool contract, bound, logs, distinct skip reasons, and prepare-ahead `result_metadata` evidence.
- `IMPLEMENTATION_REPORT.md`
  - This report.

No new modules, schedulers, executors, routers or database objects were added. `ProviderManager` remains the sole routing, fallback, retry and cooldown authority; `ToolRegistry`/`ToolExecutor` remain execution authorities.

## 3. Tests and exact results

All commands ran in the project virtual environment with Python 3.12 and pytest 9.2.0. Results below are from this session, not copied from the handoff.

| Check | Result |
|---|---|
| New regression file `tests/test_task_routing_shared_fallback.py` | **11 passed** |
| Focused routing/fallback suites (`test_automatic_model_fallback`, `test_task_routing_reliability`, `test_task_routing_snapshot`, `test_taskloom_model_routing`, `test_provider_fallback_traffic`, `test_task_model_routing`, `test_task_prepare_ahead`, `test_task_scheduler_next_hint`, `test_task_workflow_chain`, `test_task_routing_shared_fallback`) | **152 passed** |
| Broader routing/Model Testing/health/scheduler/task suites (39 files: `test_ai_fallback_logging`, `test_dynamic_model_fallback`, `test_model_candidate_pool`, `test_model_discovery`, `test_model_tester`, `test_model_tester_results`, `test_model_tester_snapshot`, `test_task_fallback_classification`, `test_task_fallback_cooldown`, `test_task_scheduler`, `test_task_ai_preparation`, `test_task_execution`, `test_task_source_fidelity`, `test_task_request_efficiency`, `test_task_hardening`, `test_task_reliability_repair`, `test_task_repository`, `test_task_restart_recovery`, `test_task_send_execution`, `test_task_conditional_branches`, `test_task_action_chains`, `test_task_management`, `test_task_wizard`, `test_task_creation_diagnostics`, `test_gemini_model_discovery`, `test_gemini_model_selection`, `test_13_model_selection`, `test_34_ai_model_ui`, `test_taskloom_model_selector_catalog`, `test_taskloom_post_send`, `test_taskloom_edit_round_trip`, `test_taskloom_selection`, `test_task_durable_wait`, `test_task_durable_answer`, `test_task_multi_question`, `test_task_trigger_events`, `test_task_list_reliability`, `test_task_transport_evidence`, `test_task_request_optimizations`) | **873 passed** |
| Full suite `python -m pytest -q` | **8561 passed, 27 skipped in 213.47s (exit 0)** |
| `python -m py_compile backend/ai/providers/manager/manager.py backend/ai/task_execution.py` | exit 0 |
| `python -m compileall -q backend tests` | exit 0 |
| `git diff --check` | exit 0 |

One intermediate full-suite run failed three legacy tests (`test_10_tool_calls.py::test_provider_failure_error`, `test_11_runtime_wiring.py::test_provider_manager_falls_back_on_success_false`, `test_11_runtime_wiring.py::test_provider_manager_emergency_fallback_never_fake_success`) because test provider doubles use the default `ProviderConfig(enabled=False)` while reporting `health() == {"healthy": True}`. The explicit manual enablement check was kept in the manual routing candidate path, and the general skip path continues to trust `provider.health()` so existing automatic routing tests and production adapter health contracts stay unchanged. Those three tests plus the new and automatic-fallback suites passed on rerun.

## 4. Limitations and what is unverified

- **No live Task #22 execution was performed.** The real Telegram bio update, real Supabase task row, real provider quota/cooling state and actual `gemini-3.5-flash` 429 recovery were not observed. The fix is verified with scripted providers and the in-memory repository.
- **Model Testing candidate source is process state.** The shared pool is the existing `ProviderManager._model_candidates` feed populated by Model Testing and restored from `ai_model_candidates:v1`. No live Model Testing run was made.
- **Rate-limit and quarantine state is process-local**, as before. Restart clears live cooldowns/quarantine; persisted fallback settings remain.
- **No automatic fallback UI change.** The settings panel still controls the global Automatic Fallback switch; manual routes with `fallback=true` now keep the shared pool independent of that switch. No UI change was made or manually viewed.
- **No deployment or production change** was made. Render, Supabase schema/rows and environment variables were untouched.
- The preserved latency reference example below is kept because `tests/test_ai_latency_instrumentation.py` parses it from this report.

## 5. Preserved reference example (latency instrumentation)

```
AI_LATENCY_TRACE id=9f3a1c7d2e40 outcome=success total_ms=1619.8 stage_count=11 dropped=0 skipped=0 provider=gemini model=gemini-2.5-flash provider_calls=2 provider_retries=0 tool_calls=0 db_calls=6 db_ms=48.2 stages=telegram_update:1.8:ok,semaphore_wait:0.3:ok,config_load:12.4:ok,telegram_context:41.6:ok(messages=10),ai_history_restore:26.7:ok(depth=1,count=50),context_build:1.2:ok(depth=1),prompt_build:8.9:ok(depth=1),provider_request:1498.3:ok(depth=1,attempt=1,call=primary),conversation_update:0.6:ok(depth=1),ai_engine:1536.9:ok,telegram_delivery:26.8:ok(chunks=1)
```
