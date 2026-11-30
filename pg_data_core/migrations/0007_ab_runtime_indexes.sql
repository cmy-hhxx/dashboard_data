-- Migration 0007: Internal Eval Queue & Streaming Progress Indexes on ab_*
-- Idempotent additive migration on top of 0001..0006.

CREATE INDEX IF NOT EXISTS idx_ab_rounds_status_created
    ON public.ab_rounds (status, created_at ASC, round_id ASC);

CREATE INDEX IF NOT EXISTS idx_ab_cases_round_cand_status
    ON public.ab_candidate_cases (round_id, candidate_id, status);

CREATE INDEX IF NOT EXISTS idx_ab_cases_round_seq_ready
    ON public.ab_candidate_cases (round_id, change_seq ASC)
    WHERE status = 'ready';

CREATE INDEX IF NOT EXISTS idx_ab_events_round_level
    ON public.ab_run_events (round_id, level, event_id DESC);
