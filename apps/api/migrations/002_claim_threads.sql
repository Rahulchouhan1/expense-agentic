CREATE TABLE IF NOT EXISTS expense_claim_policy_threads (
    draft_id uuid NOT NULL REFERENCES expense_claim_drafts(id),
    revision integer NOT NULL,
    state jsonb NOT NULL,
    messages jsonb NOT NULL DEFAULT '[]'::jsonb,
    PRIMARY KEY (draft_id, revision)
);
