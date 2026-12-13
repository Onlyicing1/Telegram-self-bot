-- Per-task AI model routing (Taskloom).
--
-- WHY THIS IS NEEDED
--   A durable task may generate its content with an AI model on every run.
--   Until now the provider/model was an owner-wide setting only. A task now
--   stores its OWN choice: one exact (provider, model) plus an optional
--   bounded, ordered fallback list (same-provider or cross-provider).
--
--   The value is part of the task DEFINITION, so it belongs beside
--   ``ai_instruction`` — not in a side table, not in memory. A task that keeps
--   the default (auto) routing stores nothing here, so this migration is
--   additive and changes no existing row's behaviour.
--
-- SHAPE (validated in code by backend/ai/task_model_routing.py)
--   {}                                                     -> auto (default)
--   {"mode":"manual","provider":"openai","model":"gpt-4o-mini",
--    "fallback":true,"fallback_scope":"same_provider",
--    "fallbacks":[{"provider":"openai","model":"gpt-4o"}]}
--
-- APPLY MANUALLY. This migration is deliberately NOT executed by the delivery
-- that added it: it touches the live database, which the owner applies.

ALTER TABLE public.ai_tasks
    ADD COLUMN IF NOT EXISTS model_routing jsonb NOT NULL DEFAULT '{}'::jsonb;

-- A definition is a small bounded object, never a document. The application
-- already refuses anything larger; this constraint is the structural backstop.
ALTER TABLE public.ai_tasks
    DROP CONSTRAINT IF EXISTS ai_tasks_model_routing_object_check;
ALTER TABLE public.ai_tasks
    ADD CONSTRAINT ai_tasks_model_routing_object_check
    CHECK (jsonb_typeof(model_routing) = 'object');

COMMENT ON COLUMN public.ai_tasks.model_routing IS
    'Per-task AI model routing: {} = auto (existing default routing); otherwise '
    'the primary provider/model and the bounded ordered fallback list.';

-- PostgREST caches the schema; reload it so the new column is usable without
-- waiting for the next automatic refresh.
NOTIFY pgrst, 'reload schema';
