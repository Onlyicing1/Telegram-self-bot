/*
# ai_task_occurrences.model_routing — immutable routing snapshot

This version is the applied database migration `20261210100017`,
`add_occurrence_model_routing`. The live column is:

    jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (jsonb_typeof(model_routing) = 'object')

This file records that change in the repository. It is idempotent, so applying
it to the already-migrated project changes nothing (the version is recorded
there and the statement is a no-op).

An occurrence receives a COPY of `ai_tasks.model_routing` at creation and the
column is immutable afterwards: claim, retry, resume and terminal transitions
never write it. Historical rows keep `{}`; they are never backfilled or
overwritten.
*/
ALTER TABLE ai_task_occurrences
    ADD COLUMN IF NOT EXISTS model_routing jsonb NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE ai_task_occurrences
    DROP CONSTRAINT IF EXISTS ai_task_occurrences_model_routing_object;
ALTER TABLE ai_task_occurrences
    ADD CONSTRAINT ai_task_occurrences_model_routing_object
    CHECK (jsonb_typeof(model_routing) = 'object');

NOTIFY pgrst, 'reload schema';
