/*
# ai_tasks.model_routing — immutable task-level provider/model choice

The live project already carries this column: Task #22 stores a manual Gemini
route with fallback enabled and an empty fallback candidate list. The exact
remote migration version for the `ai_tasks` column is not recorded in this
repository's migration history, so this file is the repository-side
reconciliation for fresh databases. It is idempotent and additive only.

The occurrence snapshot (`20261210100017_add_occurrence_model_routing.sql`)
copies this object ONCE at creation. No backfill is performed here: an
occurrence created before the column existed keeps `{}` and reads the task row
at execution time without writing the task's value back over history.

`{}` means "no task-level route": execution keeps the existing global provider
selection. A manual route is bounded application-side to:
{mode, provider, model, fallback: {enabled, scope, candidates}}.
*/
ALTER TABLE ai_tasks
    ADD COLUMN IF NOT EXISTS model_routing jsonb NOT NULL DEFAULT '{}'::jsonb;

ALTER TABLE ai_tasks
    DROP CONSTRAINT IF EXISTS ai_tasks_model_routing_object;
ALTER TABLE ai_tasks
    ADD CONSTRAINT ai_tasks_model_routing_object
    CHECK (jsonb_typeof(model_routing) = 'object');

NOTIFY pgrst, 'reload schema';
