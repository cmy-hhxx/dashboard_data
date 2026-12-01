-- Migration 0008: Add extensible eval_type track column on ab_rounds (rsi / internal_eval / future tracks).
-- Existing historical rounds default to 'rsi'; no rigid CHECK constraint so new enum values can be added smoothly.

ALTER TABLE public.ab_rounds
    ADD COLUMN IF NOT EXISTS eval_type TEXT NOT NULL DEFAULT 'rsi';

CREATE INDEX IF NOT EXISTS idx_ab_rounds_eval_type_rel
    ON public.ab_rounds (product, eval_type, model, released_at DESC, round_id DESC);
