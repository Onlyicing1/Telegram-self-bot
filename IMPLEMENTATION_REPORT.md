# IMPLEMENTATION REPORT — Taskloom Post-Send Message Behavior

## 1. Delivered behavior

A Taskloom **message** task now asks what should happen after the message is
sent. The choice is made with three inline buttons on the existing message
Details step, after the owner enters the message text:

| Button | Action chain |
| --- | --- |
| `Keep Message` | one `send_message` action; no wait, no delete |
| `Delete Instantly` | `send_message` → durable 2-second wait → `delete_message_by_id` |
| `Delete After Delay` | `send_message` → durable user-selected wait → `delete_message_by_id` |

The selected behavior is shown in the same wizard message:

- Details step: `After send: Keep Message`, `After send: Delete after 2 seconds`,
  or `After send: Delete after N minutes`.
- `Delete After Delay` adds one `Set delete delay…` input row. The owner sends a
  whole number of minutes (the existing custom-delay unit, 1–1440).
- Review and Edit-hub screens show the selected behavior.
- Choosing a different task action resets the behavior to `Keep Message`.

Exact button labels are preserved. No extra confirmation step was added.

## 2. Relationship to the live Task System

The upstream branch already contained the send-wait-delete execution contract
and its verified Render behavior. The owner reports Task 36:
sent once, persisted the relative boundary after send completion, resumed
without repeating the send, deleted the exact message, and finished with
`status=succeeded`, `attempt=1`.

This delivery does not replace that mechanism. It adds the three-choice
wizard UI on top of it and keeps the one execution path:

- `not_before_seconds` is the relative wait field.
- Bounded to 1–86400 seconds; mutually exclusive with an absolute `not_before`
  on the same action.
- Resolved only after the preceding action succeeds.
- Persisted as an absolute `wait_until` on the action run and as the
  occurrence's `retry_pending` + `retry_at` eligibility pair.
- A restart resumes the SAME recorded instant instead of starting a fresh wait.
- A wait consumes no attempt. A failed send does not start the wait or delete.

No competing relative-wait field was kept, and no second scheduler, executor,
Telegram client, update loop, database table, migration, or deletion mechanism
was added.

## 3. Exact message provenance

The wizard's delete action targets the message the send produced:

```json
{
  "name": "delete_message_by_id",
  "arguments": {
    "message_id": {"$ref": {"action": 1, "field": "message_id"}},
    "chat_id": {"$ref": {"action": 1, "field": "chat_id"}}
  },
  "not_before_seconds": 2
}
```

`SendMessageTool` records the returned `message_id` and `chat_id`, and declares
them as consumable output fields. It never invents an id when Telegram does not
return one; a later delete reference then fails instead of guessing.

`DeleteMessageByIdTool` accepts `chat_id` only as a provenance check. It must
equal the trusted chat of the run; a mismatch deletes nothing and cannot
redirect the deletion to another chat.

The custom-delay choice reuses the existing minute-based input and stores
`not_before_seconds = minutes × 60`. The fixed instant choice stores `2`.
Editing a stored chain detects both forms; a chain it cannot faithfully
reproduce is refused, never shortened.

## 4. Files changed in this delivery

- `backend/ai/task_wizard.py` — post-send choice constants, draft field,
  labels, two-action builder, review row, and exact edit round-trip detection.
- `backend/bot/handlers/taskloom.py` — three exact inline buttons, selected
  behavior feedback, delay input, reset on action change, and Edit-hub line.
- `backend/ai/tools/delete.py` — optional `chat_id` provenance check against the
  trusted run context.
- `tests/test_taskloom_post_send.py` — focused post-send tests.
- `tests/test_task_workflow_chain.py` — expected exact `chat_id` reference and
  the new `After send` review row.
- `IMPLEMENTATION_REPORT.md` — this report.

The merge commit also integrates 19 upstream commits that were already on
`origin/main` (workflow execution, relative waits, database restriction
handling, appearance/bandwidth work). Those changes are not re-described here
and were not modified except where the post-send UI needed to sit on the live
wait contract.

## 5. Tests and validation

Focused post-send suite:

```text
tests/test_taskloom_post_send.py
29 passed
```

All Task System and Taskloom suites:

```text
tests/test_task*.py tests/test_taskloom*.py
1109 passed, 1 failed
```

The single failure is pre-existing and was recorded by the upstream workflow
delivery:

```text
tests/test_task_scheduler.py::test_recovered_interrupted_occurrence_is_picked_up_by_run_once
Task 1 was not scheduled: interval advancement exceeded bound
```

It is unrelated to post-send behavior and was not changed.

Focused coverage includes:

- Keep creates exactly one `send_message` action.
- Instant creates `send_message` → 2-second durable wait → delete.
- Delay preserves the owner-selected minutes.
- The delete action references exactly action 1 `message_id` and `chat_id`.
- Each of the three button callbacks selects the right behavior.
- Invalid behavior, missing delay, zero/out-of-range delay, and contradictory
  absolute/relative waits fail safely.
- The occurrence parks after send, resumes with the same recorded instant, does
  not repeat the send, and deletes the exact recorded message.
- The real send tool records Telegram's returned identity and never invents one.
- The real delete tool refuses a different chat argument.

Static checks:

```text
python3 -m compileall -q backend        passed
git diff --check                        passed
```

## 6. Not verified from this workspace

- No deployment was triggered and no Render setting, environment variable, or
  deployment configuration was changed.
- The inline UI was not visually inspected in Telegram from this workspace.
- The merged code was not exercised on Render or against live Telegram.
- The separate pre-existing scheduler failure above remains unresolved.

## 7. Delivery

Feature merge commit:

```text
b1950a58980d09be133746eb48abbda40aed1968
```

This report is committed immediately after it on `main`. Remote HEAD, local
HEAD, ancestry, and the final working tree are verified after the push and
reported in the delivery message.
