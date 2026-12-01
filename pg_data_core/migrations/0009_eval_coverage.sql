-- Migration 0009: Structured eval_coverage & failed_components on eval_outputs and ab_candidate_cases.
-- Aligns with eval_harness r534+ structured coverage contract while keeping legacy rows NULL.

ALTER TABLE public.eval_outputs
    ADD COLUMN IF NOT EXISTS eval_coverage TEXT
        CHECK (eval_coverage IS NULL OR eval_coverage IN ('complete', 'partial')),
    ADD COLUMN IF NOT EXISTS failed_components JSONB;

CREATE INDEX IF NOT EXISTS idx_eval_outputs_partial
    ON public.eval_outputs (model, biz_day, input_id)
    WHERE eval_coverage = 'partial';

ALTER TABLE public.ab_candidate_cases
    ADD COLUMN IF NOT EXISTS eval_coverage TEXT
        CHECK (eval_coverage IS NULL OR eval_coverage IN ('complete', 'partial')),
    ADD COLUMN IF NOT EXISTS failed_components JSONB;
