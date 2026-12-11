-- Migration 005: Links each draft to the authenticated IAM user (user_id, created_by, branch_id).
-- Used by apps/api/main.py:_assert_draft_access() and list_user_drafts().
ALTER TABLE expense_claim_drafts
    ADD COLUMN IF NOT EXISTS user_id integer,
    ADD COLUMN IF NOT EXISTS created_by text,
    ADD COLUMN IF NOT EXISTS branch_id integer;

CREATE INDEX IF NOT EXISTS idx_expense_claim_drafts_user_id
    ON expense_claim_drafts (user_id, updated_at DESC);
