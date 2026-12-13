/*
# ai_task_occurrences.model_routing — immutable routing snapshot

Applied to the live project under version `20261210100017`
(`add_occurrence_model_routing`). The live column is:

    jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (jsonb_typeof(model_routing) = 'object')

This repository file records that change. It is idempotent, so applying it to
the already-migrated project changes nothing.

The task-level contract lives in
`supabase/migrations/20261209000000_add_task_model_routing.sql` and is
validated by `backend/ai/task_model_routing.py`. An occurrence receives a COPY
of `ai_tasks.model_routing` at creation and the column is immutable afterwards:
claim, retry, resume and terminal transitions never write it. Historical rows
keep `{}`; they are never backfilled or overwritten.
*/
ALTER TABLE public.ai_task_occurrences
    ADD COLUMN IF NOT EXISTS model_routing jsonb NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE public.ai_task_occurrences
    DROP CONSTRAINT IF EXISTS ai_task_occurrences_model_routing_object_check;
ALTER TABLE public.ai_task_occurrences
    ADD CONSTRAINT ai_task_occurrences_model_routing_object_check
    CHECK (jsonb_typeof(model_routing) = 'object');

COMMENT ON COLUMN public.ai_task_occurrences.model_routing IS
    'Immutable snapshot of ai_tasks.model_routing copied at occurrence creation; '
    '{} on historical rows and never rewritten by retry, resume or terminal writes.';

NOTIFY pgrst, 'reload schema';
