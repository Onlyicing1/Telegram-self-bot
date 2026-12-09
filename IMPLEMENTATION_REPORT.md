# IMPLEMENTATION REPORT — Taskloom Post-Send Message Behavior

## 1. Delivered behavior

A Taskloom **message** task now asks what should happen after the message is sent.
The choice is made with three inline buttons on the existing message Details
step, after the owner enters the message text:

| Button | Action chain |
| --- | --- |
| `Keep Message` | one `send_message` action; no wait, no delete |
| `Delete Instantly` | `send_message` → durable 2-second wait → `delete_message_by_id` |
| `Delete After Delay` | `send_message` → durable user-selected wait → `delete_message_by_id` |

The selected behavior is shown in the same wizard message:

- Details step: `After send: Keep Message`, `After send: Delete after 2 seconds`,
  or `After send: Delete after N seconds`.
- `Delete After Delay` adds one `Set delete delay…` input row. The owner sends a
  whole number of seconds; the same step is re-rendered with the new value.
- Review and Edit-hub screens show the selected behavior.
- Choosing a different task action resets the behavior to `Keep Message`.

Exact button labels are preserved. No extra confirmation step was added.

## 2. Live Task System context

The owner reports that the live Task System workflow was verified on Render:
Task 36 sent once, persisted the relative boundary after send completion,
resumed without repeating the send, deleted the exact message, and finished
with `status=succeeded`, `attempt=1`.

This checkout did **not** contain a persisted relative-wait field before this
change; `not_before` is an absolute instant resolved at creation. The relative
wait was therefore added as a bounded extension of the existing durable wait
contract, not as a second execution path. The live Render behavior was not
re-run from this workspace.

## 3. Durable execution contract

`wait_after_seconds` is the relative form of the existing wait:

- Bounded whole number: `1`–`86400` seconds.
- Only valid on action 2 or later; action 1 has nothing to wait for.
- Cannot coexist with `not_before` on the same action.
- Cannot follow a condition action.
- Validated at the untrusted candidate boundary, again at task creation, and
  again immediately before execution.
- The boundary is computed only **after the previous action succeeds**, as
  `now + seconds`.
- The chain parks through the existing occurrence eligibility pair:
  `status=retry_pending` and `retry_at=<boundary>`. The same metadata carries
  `waiting_action` and `waiting_until`.
- A resumed occurrence reuses the persisted `waiting_until` instead of starting
  a fresh wait, so a restart cannot postpone or repeat the delete.
- A wait consumes no attempt. A failed send does not start the wait or the
  delete.

The delete action is an ordinary chained action:

```json
{
  "name": "delete_message_by_id",
  "arguments": {
    "message_id": {"$ref": {"action": 1, "field": "message_id"}},
    "chat_id": {"$ref": {"action": 1, "field": "chat_id"}}
  },
  "wait_after_seconds": 2
}
```

`SendMessageTool` now records the Telegram result's exact `message_id` and
`chat_id` in its durable action output, and declares those fields as
consumable. `DeleteMessageByIdTool` accepts `chat_id` only as a provenance
check: it must equal the trusted chat from the run context. A mismatch deletes
nothing, and the argument can never redirect the deletion to another chat.

## 4. Architecture preserved

- One `TaskScheduler`.
- One `TaskExecutionCoordinator` / `ToolExecutor` execution authority.
- Existing action-chain and `$ref` resolution.
- Existing occurrence persistence, `retry_pending` / `retry_at` parking, and
  recovery behavior.
- Existing `TaskCreationService` and `TaskManagementService` CAS update path.
- No second scheduler, executor, Telegram client, update loop, or deletion
  mechanism.
- No database tables, migrations, Supabase writes, Render settings,
  environment variables, or deployment configuration changes.

## 5. Files changed

- `backend/ai/task_contract.py` — `WAIT_AFTER_KEY`, bounds, and
  `resolve_relative_waits`.
- `backend/ai/task_candidate.py` — preserves and validates the relative-wait
  field at the untrusted boundary.
- `backend/ai/task_creation.py` — creation-time relative-wait validation.
- `backend/ai/task_execution.py` — computes the boundary after the previous
  action completes; reuses persisted `waiting_until` on resume; parks through
  the existing retry pair.
- `backend/ai/task_interpreter.py` — declares `wait_after_seconds` in the
  candidate schema.
- `backend/ai/task_wizard.py` — draft fields, behavior labels, delay parser,
  chain builder, review row, and exact edit prefill detection.
- `backend/bot/handlers/taskloom.py` — inline buttons, selected-behavior
  feedback, delay input, reset on action change, and Edit-hub display.
- `backend/ai/tools/message.py` — returns and declares the exact sent
  `message_id` and `chat_id`.
- `backend/ai/tools/delete.py` — optional `chat_id` provenance check against
  trusted context.
- `tests/test_taskloom_post_send.py` — 30 focused test cases.

Feature commit:
`ec5e390f5054c5c3cdcd22df3331eac99ee6e2de`.

## 6. Tests and validation

Focused post-send suite:

```text
tests/test_taskloom_post_send.py
30 passed
```

Related Task System suites:

```text
tests/test_task_action_chains.py
tests/test_task_restart_recovery.py
tests/test_task_wizard.py
tests/test_task_durable_wait.py
tests/test_task_send_execution.py
tests/test_taskloom_editor_ux.py
tests/test_taskloom_input_ux.py
tests/test_taskloom_ui.py
tests/test_task_reliability_repair.py
```

Combined result:

```text
288 passed, 1 warning
```

The focused cases cover:

- Keep creates exactly one `send_message` action.
- Instant creates `send_message` → 2-second wait → delete.
- Delay preserves the owner-selected value.
- The delete action references exactly action 1 `message_id` and `chat_id`.
- Each of the three button callbacks selects the right behavior.
- Invalid behavior, missing delay, out-of-range delay, first-action wait, and
  contradictory absolute/relative waits fail safely.
- The occurrence parks after send, resumes with the same stored boundary, does
  not repeat the send, and deletes the exact recorded message.
- The real send tool records Telegram's returned identity and never invents one.
- The real delete tool refuses a different chat argument.

Static checks:

```text
python3 -m compileall -q backend        passed
git diff --check                        passed
```

The full repository test suite was not run; only the Task System and Taskloom
suites above.

## 7. Not verified from this workspace

- No deployment was triggered and no Render setting, environment variable, or
  deployment configuration was changed.
- The inline UI was not visually inspected in Telegram from this workspace.
- The new code was not exercised on Render or against live Telegram.
- The owner-reported Render verification of Task 36 predates this change.

## 8. Remote delivery

The feature commit and this report are pushed to `origin/main`. Remote HEAD,
local HEAD, ancestry, and the final working tree are verified after the push
and reported in the delivery message.
