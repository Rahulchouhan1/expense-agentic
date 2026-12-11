-- Migration 002: Stores per-revision policy state (expense_id, branch_id, receipt_date, creation result)
-- and chat thread history. Used by apps/api/claim_threads.py and apps/api/agent_turn.py.
CREATE TABLE IF NOT EXISTS expense_claim_policy_threads (
    draft_id uuid NOT NULL REFERENCES expense_claim_drafts(id),
    revision integer NOT NULL,
    state jsonb NOT NULL,
    messages jsonb NOT NULL DEFAULT '[]'::jsonb,
    PRIMARY KEY (draft_id, revision)
);
