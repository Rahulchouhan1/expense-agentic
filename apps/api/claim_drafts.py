"""Draft persistence, revision locking, amount reconciliation, and confirmation checkpoints.

Where this sits in the flow:
  - agent_turn.py calls get_draft(), find_draft_for_receipt(), draft_response(), evaluate(), read_messages()
  - main.py calls list_user_drafts(), get_draft(), confirm_review(), replace_receipt()
  - Tables used: expense_claim_drafts, expense_claim_draft_messages,
                 expense_claim_policy_threads, expense_claim_receipt_versions
"""
from decimal import Decimal
from os import getenv
from typing import Annotated, Literal
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb
from pydantic import BaseModel, Field, StringConstraints

from apps.api.flow_debug import pause_flow
from apps.api.database import connect
from apps.api.receipt_review import AmountCheck, ClaimDetails, review_receipt
from packages.documents.voucher import PageReceipt

EmployeeMessage = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)]


# In-memory representation of a chat message stored in expense_claim_draft_messages
class DraftMessage(BaseModel):
    revision: int | None = None
    role: Literal["employee", "assistant"]
    content: str


# Raw row structure from the expense_claim_drafts PostgreSQL table
class DraftState(BaseModel):
    id: UUID
    receipt_id: UUID
    revision: int = 1
    claimed_paise: int | None = None
    category: str | None = None
    description: str = ""
    user_id: int | None = None
    created_by: str | None = None
    branch_id: int | None = None
    pages: list[PageReceipt]


# API response model: DraftState + computed status, amount_check, and message history
class DraftResponse(DraftState):
    status: Literal["awaiting_details", "needs_correction", "needs_review", "ready_for_policy"]
    amount_check: AmountCheck | None = None
    messages: list[DraftMessage]


# Raised whenever a request targets an outdated draft revision (mapped to HTTP 409 in main.py)
class DraftConflict(RuntimeError):
    pass


# Evaluates whether claimed_paise matches the extracted receipt total (via receipt_review.py).
# Returns (status, prompt_message, AmountCheck). Only "ready_for_policy" allows policy checks to run.
def evaluate(draft: DraftState) -> tuple[str, str, AmountCheck | None]:
    if draft.claimed_paise is None:
        return "awaiting_details", "What amount are you claiming in INR?", None

    claim = ClaimDetails(
        claimed_amount=Decimal(draft.claimed_paise) / 100,
        category=draft.category or None,
        description=draft.description,
    )
    check = review_receipt(draft.pages, claim).amount_check
    if getenv("EXPENSE_DEBUG_AMOUNT_CHECK") == "1":
        breakpoint()
    else:
        pause_flow("amount_check")
    if check.status == "needs_review":
        return "needs_review", check.message, check
    if check.status == "mismatch":
        claimed = Decimal(check.claimed_paise) / 100
        receipt = Decimal(check.receipt_paise) / 100
        question = (
            f"You claimed ₹{claimed:,.2f}. The receipt shows ₹{receipt:,.2f}. "
            "Reply with the amount you want to claim after checking the receipt."
        )
        return "needs_correction", question, check
    return (
        "ready_for_policy",
        "The claimed amount matches the extracted receipt total. Your draft is saved for policy validation.",
        check,
    )


# Combines a DraftState DB row with its evaluated amount_check and message log into a DraftResponse
def draft_response(state: DraftState, messages: list[DraftMessage]) -> DraftResponse:
    status, _, check = evaluate(state)
    return DraftResponse(**state.model_dump(), status=status, amount_check=check, messages=messages)


# Reads all chat messages linked to a draft from expense_claim_draft_messages
def read_messages(db: Connection[DictRow], draft_id: UUID) -> list[DraftMessage]:
    rows = db.execute(
        """
        SELECT revision, role, content FROM expense_claim_draft_messages
        WHERE draft_id = %s ORDER BY revision, CASE role WHEN 'employee' THEN 0 ELSE 1 END
        """,
        (draft_id,),
    ).fetchall()
    return [DraftMessage.model_validate(row) for row in rows]


# Inserts one employee/assistant turn pair into expense_claim_draft_messages
def save_turn(db: Connection[DictRow], draft: DraftState, message: str, answer: str) -> None:
    db.execute(
        """
        INSERT INTO expense_claim_draft_messages (draft_id, revision, role, content)
        VALUES (%s, %s, 'employee', %s), (%s, %s, 'assistant', %s)
        """,
        (draft.id, draft.revision, message, draft.id, draft.revision, answer),
    )


# Looks up an existing draft by its uploaded receipt_id (prevents duplicate drafts for same receipt)
def find_draft_for_receipt(receipt_id: UUID) -> DraftResponse | None:
    with connect() as db:
        row = db.execute(
            "SELECT * FROM expense_claim_drafts WHERE receipt_id = %s FOR SHARE", (receipt_id,)
        ).fetchone()
        if row is None:
            return None
        state = DraftState.model_validate(row)
        return draft_response(state, read_messages(db, state.id))


# Loads a single draft by its UUID and computes its latest status + amount_check
def get_draft(draft_id: UUID) -> DraftResponse | None:
    with connect() as db:
        row = db.execute(
            "SELECT * FROM expense_claim_drafts WHERE id = %s FOR SHARE", (draft_id,)
        ).fetchone()
        if row is None:
            return None
        state = DraftState.model_validate(row)
        return draft_response(state, read_messages(db, state.id))


# Returns the user's most recent drafts for the left sidebar "Recent sessions" list
def list_user_drafts(user_id: int, limit: int = 12) -> list[dict]:
    with connect() as db:
        rows = db.execute(
            """
            SELECT id, receipt_id, claimed_paise, category, description, revision, branch_id, updated_at
            FROM expense_claim_drafts
            WHERE user_id = %s
            ORDER BY updated_at DESC
            LIMIT %s
            """,
            (user_id, limit),
        ).fetchall()
        return [dict(row) for row in rows]


# Records a human checkpoint decision (Confirm draft, Reject, or Exception decision):
# bumps draft.revision by +1, creates the matching policy_threads row, and saves the action summary message.
def confirm_review(draft_id: UUID, revision: int, summary: str, policy_inputs: dict,
                   *, action: str = "Confirm draft") -> DraftResponse:
    with connect() as db:
        if action.startswith("Reject"):
            active = db.execute(
                "SELECT revision FROM expense_claim_drafts WHERE id = %s FOR UPDATE", (draft_id,)
            ).fetchone()
            if not active or active["revision"] != revision:
                raise DraftConflict("The draft changed. Refresh it before recording a decision.")
            thread = db.execute(
                "SELECT state FROM expense_claim_policy_threads WHERE draft_id = %s AND revision = %s",
                (draft_id, revision),
            ).fetchone()
            if thread and thread["state"].get("creation"):
                raise DraftConflict("A creation attempt is already recorded. Refresh the draft.")
        row = db.execute(
            "UPDATE expense_claim_drafts SET revision = revision + 1, updated_at = now() "
            "WHERE id = %s AND revision = %s RETURNING *", (draft_id, revision)
        ).fetchone()
        if row is None:
            raise DraftConflict("The draft changed. Review the current details before confirming.")
        state = DraftState.model_validate(row)
        db.execute(
            "INSERT INTO expense_claim_policy_threads (draft_id, revision, state) VALUES (%s, %s, %s)",
            (draft_id, state.revision, Jsonb(policy_inputs)),
        )
        save_turn(db, state, action, summary)
        return draft_response(state, read_messages(db, state.id))

# Swaps in a newly uploaded receipt on an existing draft, archives the old receipt_id in
# expense_claim_receipt_versions, bumps revision by +1, and re-runs evaluate().
def replace_receipt(draft: DraftResponse, receipt_id: UUID, pages: list[PageReceipt]) -> DraftResponse:
    with connect() as db:
        row = db.execute(
            """
            UPDATE expense_claim_drafts
            SET receipt_id = %s, pages = %s, revision = revision + 1, updated_at = now()
            WHERE id = %s AND revision = %s
            RETURNING *
            """,
            (receipt_id, Jsonb([page.model_dump(mode="json") for page in pages]), draft.id, draft.revision),
        ).fetchone()
        if row is None:
            raise DraftConflict("The draft changed. Reload before replacing its receipt.")
        state = DraftState.model_validate(row)
        db.execute(
            "INSERT INTO expense_claim_receipt_versions VALUES (%s, %s, %s)",
            (state.id, state.revision, draft.receipt_id),
        )
        _, answer, _ = evaluate(state)
        save_turn(db, state, "Replace receipt", "Receipt replaced. " + answer)
        return draft_response(state, read_messages(db, state.id))
