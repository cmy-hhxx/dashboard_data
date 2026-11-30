-- Migration 0006: Forecast Evaluation Layer (供数 + 幂等回写 + 每日快照)
-- Brings public base tables from 23 -> 26 (+ 3 materialized views).
-- Idempotent additive migration on top of 0001..0005.

-- 1. Extend pack_files domain & kind for forecast Zstd detail packs
DO $$
DECLARE
    r RECORD;
BEGIN
    FOR r IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'public.pack_files'::regclass
          AND contype = 'c'
          AND (
              pg_get_constraintdef(oid) LIKE '%domain%'
              OR pg_get_constraintdef(oid) LIKE '%kind%'
          )
    LOOP
        EXECUTE format('ALTER TABLE public.pack_files DROP CONSTRAINT IF EXISTS %I', r.conname);
    END LOOP;
END $$;

ALTER TABLE public.pack_files
    ADD CONSTRAINT chk_pack_files_domain
    CHECK (domain IN ('daily', 'ab', 'ref', 'eval_eval', 'forecast'));

ALTER TABLE public.pack_files
    ADD CONSTRAINT chk_pack_files_kind
    CHECK (kind IN (
        'input', 'attribution', 'compact', 'human_read',
        'answer_only', 'reference', 'regression_case', 'eval_trial',
        'forecast_record'
    ));

-- 24. forecast_records: Per-input forecast evaluation record (1:1 with eval_inputs)
CREATE TABLE IF NOT EXISTS public.forecast_records (
    forecast_id BIGSERIAL PRIMARY KEY,
    input_id BIGINT NOT NULL UNIQUE REFERENCES public.eval_inputs(input_id) ON DELETE CASCADE,
    product TEXT NOT NULL DEFAULT 'aime',
    model TEXT NOT NULL,
    trace_id TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    biz_day DATE NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('skipped', 'no_forecast', 'unverifiable', 'pending', 'unresolved', 'revealed')),
    tier TEXT,
    forecast_type TEXT,
    asset_class TEXT,
    horizon TEXT,
    answer_at DATE,
    unverifiable_reason TEXT,
    premise_failed BOOLEAN NOT NULL DEFAULT FALSE,
    result TEXT CHECK (result IS NULL OR result IN ('correct', 'wrong', 'undetermined')),
    score DOUBLE PRECISION,
    is_correct_strict BOOLEAN,
    error_cause TEXT,
    error_cause_note TEXT,
    overall_quality DOUBLE PRECISION,
    quality_scores JSONB NOT NULL DEFAULT '{}'::jsonb,
    verdict_counts JSONB NOT NULL DEFAULT '{}'::jsonb,
    target_count INTEGER NOT NULL DEFAULT 0,
    eligible_target_count INTEGER NOT NULL DEFAULT 0,
    extractor_version TEXT,
    judge_version TEXT,
    judged_at TIMESTAMPTZ,
    detail_file_id BIGINT REFERENCES public.pack_files(file_id),
    detail_offset BIGINT,
    detail_len INTEGER,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    extra JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_forecast_records_status_due
    ON public.forecast_records (status, answer_at, input_id);
CREATE INDEX IF NOT EXISTS idx_forecast_records_model_day
    ON public.forecast_records (model, biz_day, status);
CREATE INDEX IF NOT EXISTS idx_forecast_records_trace
    ON public.forecast_records (product, model, trace_id);
CREATE INDEX IF NOT EXISTS idx_forecast_records_detail_pack
    ON public.forecast_records (detail_file_id, detail_offset)
    WHERE detail_file_id IS NOT NULL;

-- 25. forecast_targets: Per-target structured predictions, market facts & verdicts
CREATE TABLE IF NOT EXISTS public.forecast_targets (
    id BIGSERIAL PRIMARY KEY,
    forecast_id BIGINT NOT NULL REFERENCES public.forecast_records(forecast_id) ON DELETE CASCADE,
    input_id BIGINT NOT NULL REFERENCES public.eval_inputs(input_id) ON DELETE CASCADE,
    target_idx INTEGER NOT NULL DEFAULT 0,
    target_id TEXT NOT NULL,
    description TEXT,
    source TEXT,
    instrument_name TEXT,
    instrument_code TEXT,
    instrument_type TEXT,
    instrument_market TEXT,
    asset_class TEXT,
    metric TEXT,
    window_kind TEXT,
    window_phrase TEXT,
    start_date DATE,
    end_date DATE,
    due_date DATE,
    eligible BOOLEAN NOT NULL DEFAULT TRUE,
    ineligible_reasons TEXT[] NOT NULL DEFAULT '{}',
    prediction_text TEXT,
    prediction JSONB NOT NULL DEFAULT '{}'::jsonb,
    truth_status TEXT,
    truth_source TEXT,
    truth_answer TEXT,
    verdict TEXT,
    rule_verdict TEXT,
    error_note TEXT,
    extra JSONB NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT uq_forecast_targets_key UNIQUE (forecast_id, target_id)
);

CREATE INDEX IF NOT EXISTS idx_forecast_targets_input
    ON public.forecast_targets (input_id, target_idx);
CREATE INDEX IF NOT EXISTS idx_forecast_targets_due
    ON public.forecast_targets (due_date, truth_status);
CREATE INDEX IF NOT EXISTS idx_forecast_targets_asset
    ON public.forecast_targets (asset_class, verdict);

-- 26. forecast_daily_snapshots: Daily accuracy snapshots for dashboard trend chart
CREATE TABLE IF NOT EXISTS public.forecast_daily_snapshots (
    snapshot_id BIGSERIAL PRIMARY KEY,
    product TEXT NOT NULL DEFAULT 'aime',
    model TEXT NOT NULL,
    as_of DATE NOT NULL,
    user_scope TEXT NOT NULL DEFAULT 'all' CHECK (user_scope IN ('all', 'real')),
    correct_cnt INTEGER NOT NULL DEFAULT 0,
    total_cnt INTEGER NOT NULL DEFAULT 0,
    revealed_cnt INTEGER NOT NULL DEFAULT 0,
    pending_cnt INTEGER NOT NULL DEFAULT 0,
    unverifiable_cnt INTEGER NOT NULL DEFAULT 0,
    unresolved_cnt INTEGER NOT NULL DEFAULT 0,
    scanned_cnt INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    extra JSONB NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT uq_forecast_snapshots_key UNIQUE (product, model, as_of, user_scope)
);

CREATE INDEX IF NOT EXISTS idx_forecast_snapshots_lookup
    ON public.forecast_daily_snapshots (product, user_scope, as_of DESC, model);
