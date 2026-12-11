-- Migration 003: Audit archive of prior receipt_id values when a user replaces a receipt on a draft.
-- Used by apps/api/claim_drafts.py:replace_receipt().
CREATE TABLE IF NOT EXISTS expense_claim_receipt_versions (
    draft_id uuid NOT NULL REFERENCES expense_claim_drafts(id),
    replaced_at_revision integer NOT NULL CHECK (replaced_at_revision > 1),
    receipt_id uuid NOT NULL,
    PRIMARY KEY (draft_id, replaced_at_revision)
);
