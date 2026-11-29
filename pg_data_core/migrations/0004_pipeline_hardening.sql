-- Migration 0004: Pipeline State-Machine Hardening & Dynamic Model Support
-- Idempotent additive migration on top of 0001..0003.

-- 1. eval_inputs.eval_status: add explicit 'retrying' state & backfill legacy retrying rows
DO $$
DECLARE
    r RECORD;
BEGIN
    FOR r IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'public.eval_inputs'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%eval_status%'
    LOOP
        EXECUTE format('ALTER TABLE public.eval_inputs DROP CONSTRAINT IF EXISTS %I', r.conname);
    END LOOP;
END $$;

ALTER TABLE public.eval_inputs
    ADD CONSTRAINT chk_eval_inputs_eval_status
    CHECK (eval_status IN ('pending', 'claimed', 'retrying', 'evaluated', 'failed', 'skipped'));

UPDATE public.eval_inputs
SET eval_status = 'retrying'
WHERE eval_status = 'claimed'
  AND claimed_by IS NULL
  AND lease_expires_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_eval_inputs_claim_v2
    ON public.eval_inputs (model, eval_status, lease_expires_at, input_id)
    WHERE NOT is_deleted AND eval_status IN ('pending', 'claimed', 'retrying');

-- 2. eval_problems: Step 3 clustering lease state machine & poison-pill isolation
ALTER TABLE public.eval_problems
    ADD COLUMN IF NOT EXISTS cluster_status TEXT NOT NULL DEFAULT 'pending',
    ADD COLUMN IF NOT EXISTS cluster_claimed_by TEXT,
    ADD COLUMN IF NOT EXISTS cluster_lease_expires_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS cluster_attempts INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS cluster_error TEXT;

DO $$
DECLARE
    r RECORD;
BEGIN
    FOR r IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'public.eval_problems'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%cluster_status%'
    LOOP
        EXECUTE format('ALTER TABLE public.eval_problems DROP CONSTRAINT IF EXISTS %I', r.conname);
    END LOOP;
END $$;

ALTER TABLE public.eval_problems
    ADD CONSTRAINT chk_eval_problems_cluster_status
    CHECK (cluster_status IN ('pending', 'claimed', 'clustered', 'unregistered', 'failed'));

UPDATE public.eval_problems
SET cluster_status = 'clustered'
WHERE cluster_code IS NOT NULL
  AND cluster_status = 'pending';

CREATE INDEX IF NOT EXISTS idx_eval_problems_cluster_claim
    ON public.eval_problems (model, cluster_status, cluster_lease_expires_at, problem_id)
    WHERE cluster_status IN ('pending', 'claimed');

-- 3. ab_rounds.model: remove hardcoded model allowlist, enforce safe identifier regex
DO $$
DECLARE
    r RECORD;
BEGIN
    FOR r IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'public.ab_rounds'::regclass
          AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%model%'
    LOOP
        EXECUTE format('ALTER TABLE public.ab_rounds DROP CONSTRAINT IF EXISTS %I', r.conname);
    END LOOP;
END $$;

ALTER TABLE public.ab_rounds
    ADD CONSTRAINT chk_ab_rounds_model
    CHECK (model ~ '^[A-Za-z0-9_.-]+$');

-- 4. pack_files: extend domain & kind for Eval-of-Eval blob packs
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
    CHECK (domain IN ('daily', 'ab', 'ref', 'eval_eval'));

ALTER TABLE public.pack_files
    ADD CONSTRAINT chk_pack_files_kind
    CHECK (kind IN (
        'input', 'attribution', 'compact', 'human_read',
        'answer_only', 'reference', 'regression_case', 'eval_trial'
    ));
