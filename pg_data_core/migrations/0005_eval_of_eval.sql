-- Migration 0005: Eval-of-Eval (评测评测) Schema (5 Base Tables)
-- Brings public base tables from 18 -> 23 (+ 3 materialized views).

-- 19. evaluator_versions: Registry of evaluator releases & latest gate status
CREATE TABLE IF NOT EXISTS public.evaluator_versions (
    evaluator_version TEXT PRIMARY KEY,
    git_commit TEXT,
    judge_model TEXT,
    thinking TEXT,
    prompt_hash TEXT,
    prompt_summary TEXT,
    rubric_version TEXT,
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'testing', 'active', 'deprecated')),
    is_current BOOLEAN NOT NULL DEFAULT FALSE,
    last_gate_passed BOOLEAN,
    last_run_id BIGINT,
    created_by TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    extra JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_evaluator_versions_current
    ON public.evaluator_versions ((1)) WHERE is_current;

-- 20. eval_regression_sets: Versioned regression sets with configurable release gate
CREATE TABLE IF NOT EXISTS public.eval_regression_sets (
    set_id BIGSERIAL PRIMARY KEY,
    set_key TEXT NOT NULL UNIQUE,
    product TEXT NOT NULL DEFAULT 'aime',
    name TEXT NOT NULL,
    description TEXT,
    version TEXT NOT NULL DEFAULT 'v1',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    gate_config JSONB NOT NULL DEFAULT '{}'::jsonb,
    case_count INTEGER NOT NULL DEFAULT 0,
    created_by TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    extra JSONB NOT NULL DEFAULT '{}'::jsonb
);

-- 21. eval_regression_cases: Golden & badcase ground-truth cases
CREATE TABLE IF NOT EXISTS public.eval_regression_cases (
    case_id BIGSERIAL PRIMARY KEY,
    set_id BIGINT NOT NULL REFERENCES public.eval_regression_sets(set_id) ON DELETE CASCADE,
    case_key TEXT NOT NULL,
    case_type TEXT NOT NULL CHECK (case_type IN ('badcase', 'goldencase', 'edge_case')),
    model TEXT,
    source_input_id BIGINT REFERENCES public.eval_inputs(input_id) ON DELETE SET NULL,
    source_trace_id TEXT,
    question_text TEXT,
    payload_file_id BIGINT REFERENCES public.pack_files(file_id),
    payload_offset BIGINT,
    payload_len INTEGER,
    expected_max_severity TEXT NOT NULL CHECK (expected_max_severity IN ('GOLD', 'P0', 'P1', 'P2', 'P3', 'P4')),
    expected_problems JSONB NOT NULL DEFAULT '[]'::jsonb,
    severity_tolerance SMALLINT NOT NULL DEFAULT 0,
    reviewer TEXT,
    review_status TEXT NOT NULL DEFAULT 'verified'
        CHECK (review_status IN ('draft', 'verified', 'disputed', 'retired')),
    review_notes TEXT,
    tags TEXT[] NOT NULL DEFAULT '{}',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    extra JSONB NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT uq_eval_reg_cases_key UNIQUE (set_id, case_key)
);

CREATE INDEX IF NOT EXISTS idx_eval_reg_cases_set_type
    ON public.eval_regression_cases (set_id, case_type, is_active);
CREATE INDEX IF NOT EXISTS idx_eval_reg_cases_source_input
    ON public.eval_regression_cases (source_input_id) WHERE source_input_id IS NOT NULL;

-- 22. eval_eval_runs: Regression / repeatability / audit run batches & 4 headline metrics
CREATE TABLE IF NOT EXISTS public.eval_eval_runs (
    run_id BIGSERIAL PRIMARY KEY,
    run_key TEXT NOT NULL UNIQUE,
    evaluator_version TEXT NOT NULL REFERENCES public.evaluator_versions(evaluator_version),
    set_id BIGINT REFERENCES public.eval_regression_sets(set_id) ON DELETE SET NULL,
    run_kind TEXT NOT NULL CHECK (run_kind IN ('regression', 'repeatability', 'audit')),
    judge_model TEXT,
    thinking TEXT,
    repeat_k INTEGER NOT NULL DEFAULT 1 CHECK (repeat_k >= 1),
    status TEXT NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'completed', 'failed', 'cancelled')),
    total_cases INTEGER NOT NULL DEFAULT 0,
    completed_trials INTEGER NOT NULL DEFAULT 0,
    sev_exact_match_rate DOUBLE PRECISION,
    sev_within_1_rate DOUBLE PRECISION,
    sev_weighted_kappa DOUBLE PRECISION,
    evidence_closure_score DOUBLE PRECISION,
    evidence_coverage_rate DOUBLE PRECISION,
    evidence_located_rate DOUBLE PRECISION,
    problem_precision DOUBLE PRECISION,
    problem_recall DOUBLE PRECISION,
    problem_f1 DOUBLE PRECISION,
    golden_fpr DOUBLE PRECISION,
    badcase_miss_rate DOUBLE PRECISION,
    repeat_sev_agreement DOUBLE PRECISION,
    repeat_problem_jaccard DOUBLE PRECISION,
    repeat_gold_flip_rate DOUBLE PRECISION,
    metrics JSONB NOT NULL DEFAULT '{}'::jsonb,
    gate_passed BOOLEAN,
    gate_report JSONB NOT NULL DEFAULT '{}'::jsonb,
    started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    extra JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_eval_eval_runs_ver
    ON public.eval_eval_runs (evaluator_version, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_eval_eval_runs_set
    ON public.eval_eval_runs (set_id, started_at DESC);

-- 23. eval_eval_trials: Per-case x per-trial outputs & diagnostics
CREATE TABLE IF NOT EXISTS public.eval_eval_trials (
    trial_id BIGSERIAL PRIMARY KEY,
    run_id BIGINT NOT NULL REFERENCES public.eval_eval_runs(run_id) ON DELETE CASCADE,
    case_id BIGINT REFERENCES public.eval_regression_cases(case_id) ON DELETE SET NULL,
    case_key TEXT NOT NULL,
    trial_idx INTEGER NOT NULL DEFAULT 1 CHECK (trial_idx >= 1),
    source_input_id BIGINT,
    source_trace_id TEXT,
    output_id BIGINT REFERENCES public.eval_outputs(output_id) ON DELETE SET NULL,
    status TEXT NOT NULL DEFAULT 'ok' CHECK (status IN ('ok', 'failed', 'skipped')),
    actual_max_severity TEXT CHECK (actual_max_severity IS NULL OR actual_max_severity IN ('GOLD', 'P0', 'P1', 'P2', 'P3', 'P4')),
    expected_max_severity TEXT CHECK (expected_max_severity IS NULL OR expected_max_severity IN ('GOLD', 'P0', 'P1', 'P2', 'P3', 'P4')),
    sev_exact_match BOOLEAN,
    sev_diff INTEGER,
    actual_problem_count INTEGER NOT NULL DEFAULT 0,
    expected_problem_count INTEGER,
    tp_count INTEGER NOT NULL DEFAULT 0,
    fp_count INTEGER NOT NULL DEFAULT 0,
    fn_count INTEGER NOT NULL DEFAULT 0,
    evidence_total INTEGER NOT NULL DEFAULT 0,
    evidence_located INTEGER NOT NULL DEFAULT 0,
    evidence_closure_score DOUBLE PRECISION,
    eval_duration_ms DOUBLE PRECISION,
    eval_cost_usd DOUBLE PRECISION,
    attr_file_id BIGINT REFERENCES public.pack_files(file_id),
    attr_offset BIGINT,
    attr_len INTEGER,
    actual_problems JSONB NOT NULL DEFAULT '[]'::jsonb,
    diagnostics JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_eval_eval_trials_rct UNIQUE (run_id, case_key, trial_idx)
);

CREATE INDEX IF NOT EXISTS idx_eval_eval_trials_run_case
    ON public.eval_eval_trials (run_id, case_key);
CREATE INDEX IF NOT EXISTS idx_eval_eval_trials_case
    ON public.eval_eval_trials (case_id) WHERE case_id IS NOT NULL;
