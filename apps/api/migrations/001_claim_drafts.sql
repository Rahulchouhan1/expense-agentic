-- Migration 001: Core tables for conversational expense claim drafts and draft messages.
-- Used by apps/api/claim_drafts.py and apps/api/agent_turn.py.
CREATE TABLE IF NOT EXISTS expense_claim_drafts (
    id uuid PRIMARY KEY,
    receipt_id uuid NOT NULL UNIQUE,
    claimed_paise bigint CHECK (claimed_paise > 0 AND claimed_paise <= 999999999999),
    category text CHECK (length(category) BETWEEN 1 AND 80),
    description text NOT NULL DEFAULT '' CHECK (length(description) <= 500),
    pages jsonb NOT NULL CHECK (jsonb_typeof(pages) = 'array'),
    revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS expense_claim_draft_messages (
    draft_id uuid NOT NULL REFERENCES expense_claim_drafts(id),
    revision integer NOT NULL CHECK (revision > 0),
    role text NOT NULL CHECK (role IN ('employee', 'assistant')),
    content text NOT NULL CHECK (length(content) BETWEEN 1 AND 1500),
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (draft_id, revision, role)
);
