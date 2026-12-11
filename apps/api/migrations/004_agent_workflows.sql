-- Migration 004: Durable workflow runs, hash-chained step logs, and receipt fingerprint tables.
CREATE TABLE IF NOT EXISTS expense_agent_runs (
    run_id uuid PRIMARY KEY,
    draft_id uuid NOT NULL REFERENCES expense_claim_drafts(id),
    current_node text NOT NULL,
    status text NOT NULL CHECK (
        status IN (
            'running',
            'waiting_employee',
            'waiting_human_review',
            'ready_for_approval',
            'completed',
            'failed'
        )
    ),
    plan jsonb NOT NULL DEFAULT '[]'::jsonb,
    state jsonb NOT NULL DEFAULT '{}'::jsonb,
    retry_counts jsonb NOT NULL DEFAULT '{}'::jsonb,
    step_budget_remaining integer NOT NULL DEFAULT 8 CHECK (step_budget_remaining >= 0),
    cost_usd_spent numeric(10, 6) NOT NULL DEFAULT 0,
    dirty_fields text[] NOT NULL DEFAULT ARRAY[]::text[],
    idempotency_key text UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_expense_agent_runs_draft_id
    ON expense_agent_runs (draft_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS expense_agent_steps (
    id bigserial PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES expense_agent_runs(run_id),
    step_index integer NOT NULL CHECK (step_index >= 0),
    node_name text NOT NULL,
    model text,
    prompt_version text,
    tool_calls jsonb NOT NULL DEFAULT '[]'::jsonb,
    tokens_in integer NOT NULL DEFAULT 0,
    tokens_out integer NOT NULL DEFAULT 0,
    duration_ms numeric(10, 2) NOT NULL DEFAULT 0,
    outcome text NOT NULL,
    prev_hash text NOT NULL,
    entry_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, step_index)
);

CREATE TABLE IF NOT EXISTS expense_receipt_fingerprints (
    id bigserial PRIMARY KEY,
    draft_id uuid REFERENCES expense_claim_drafts(id),
    claim_id bigint,
    page_number integer NOT NULL DEFAULT 1,
    file_sha256 text NOT NULL,
    perceptual_hash text,
    ocr_fingerprint text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_receipt_fingerprints_sha
    ON expense_receipt_fingerprints (file_sha256);

CREATE INDEX IF NOT EXISTS idx_receipt_fingerprints_phash
    ON expense_receipt_fingerprints (perceptual_hash)
    WHERE perceptual_hash IS NOT NULL;
