"""Draft records, conversation history and claim creation reservations."""
from decimal import Decimal
from os import getenv
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb
from pydantic import BaseModel, StringConstraints

from apps.api.auth import AuthenticatedUser
from apps.api.flow_debug import pause_flow
from apps.api.database import connect
from packages.documents.review import AmountCheck, ClaimDetails, review_receipt
from packages.documents.voucher import PageReceipt
from apps.mcp.schemas import ClaimMutationToolResult

EmployeeMessage = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)]


class DraftMessage(BaseModel):
    revision: int | None = None
    role: Literal["employee", "assistant"]
    content: str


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


class DraftResponse(DraftState):
    status: Literal["awaiting_details", "needs_correction", "needs_review", "ready_for_policy"]
    amount_check: AmountCheck | None = None
    messages: list[DraftMessage]


class DraftConflict(RuntimeError):
    pass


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


def draft_response(state: DraftState, messages: list[DraftMessage]) -> DraftResponse:
    status, _, check = evaluate(state)
    return DraftResponse(**state.model_dump(), status=status, amount_check=check, messages=messages)


def read_messages(db: Connection[DictRow], draft_id: UUID) -> list[DraftMessage]:
    rows = db.execute(
        """
        SELECT revision, role, content FROM expense_claim_draft_messages
        WHERE draft_id = %s ORDER BY revision, CASE role WHEN 'employee' THEN 0 ELSE 1 END
        """,
        (draft_id,),
    ).fetchall()
    return [DraftMessage.model_validate(row) for row in rows]


def save_turn(db: Connection[DictRow], draft: DraftState, message: str, answer: str) -> None:
    db.execute(
        """
        INSERT INTO expense_claim_draft_messages (draft_id, revision, role, content)
        VALUES (%s, %s, 'employee', %s), (%s, %s, 'assistant', %s)
        """,
        (draft.id, draft.revision, message, draft.id, draft.revision, answer),
    )


def find_draft_for_receipt(receipt_id: UUID) -> DraftResponse | None:
    with connect() as db:
        row = db.execute(
            "SELECT * FROM expense_claim_drafts WHERE receipt_id = %s FOR SHARE", (receipt_id,)
        ).fetchone()
        if row is None:
            return None
        state = DraftState.model_validate(row)
        return draft_response(state, read_messages(db, state.id))


def get_draft(draft_id: UUID) -> DraftResponse | None:
    with connect() as db:
        row = db.execute(
            "SELECT * FROM expense_claim_drafts WHERE id = %s FOR SHARE", (draft_id,)
        ).fetchone()
        if row is None:
            return None
        state = DraftState.model_validate(row)
        return draft_response(state, read_messages(db, state.id))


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


class ThreadUpdate(BaseModel):
    revision: int
    inputs: dict
    message: EmployeeMessage | None = None
    answer: EmployeeMessage | None = None


def read_thread(draft_id: UUID) -> list[dict]:
    with connect() as db:
        return db.execute(
            "SELECT revision, state, messages FROM expense_claim_policy_threads "
            "WHERE draft_id = %s ORDER BY revision", (draft_id,)
        ).fetchall()


def save_thread(draft_id: UUID, update: ThreadUpdate) -> None:
    inputs = {key: value for key, value in update.inputs.items() if key != "creation"}
    messages = [
        DraftMessage(role=role, content=content).model_dump()
        for role, content in (("employee", update.message), ("assistant", update.answer))
        if content
    ]
    with connect() as db:
        draft = db.execute(
            "SELECT revision FROM expense_claim_drafts WHERE id = %s FOR UPDATE", (draft_id,)
        ).fetchone()
        if not draft or draft["revision"] != update.revision:
            raise DraftConflict("The draft changed. Reload the conversation.")
        db.execute(
            """INSERT INTO expense_claim_policy_threads (draft_id, revision, state, messages)
               VALUES (%s, %s, %s, %s)
               ON CONFLICT (draft_id, revision) DO UPDATE SET state = EXCLUDED.state ||
               (expense_claim_policy_threads.state - ARRAY['revision', 'expense_id', 'branch_id',
                'receipt_date', 'bill_number', 'confirmed_vendor']),
               messages = expense_claim_policy_threads.messages || EXCLUDED.messages""",
            (draft_id, update.revision, Jsonb(inputs), Jsonb(messages)),
        )


def _create_initial_draft(
    *,
    receipt_id: UUID,
    pages: list[PageReceipt],
    user: AuthenticatedUser,
) -> DraftResponse:
    """Create a fresh draft shell owned by user without running legacy 1-shot LLM extraction."""
    with connect() as db:
        row = db.execute(
            """
            INSERT INTO expense_claim_drafts
                (id, receipt_id, claimed_paise, category, description, pages, user_id, created_by, branch_id)
            VALUES (%s, %s, NULL, NULL, '', %s, %s, %s, %s)
            ON CONFLICT (receipt_id) DO NOTHING
            RETURNING *
            """,
            (
                uuid4(),
                receipt_id,
                Jsonb([p.model_dump(mode="json") for p in pages]),
                user.user_id,
                user.creator_fields()["created_by"],
                user.effective_branch_id(),
            ),
        ).fetchone()
        if row is None:
            existing = db.execute(
                "SELECT * FROM expense_claim_drafts WHERE receipt_id = %s FOR SHARE",
                (receipt_id,),
            ).fetchone()
            state = DraftState.model_validate(existing)
        else:
            state = DraftState.model_validate(row)
        return draft_response(state, read_messages(db, state.id))


def _load_thread_state(draft_id: UUID, revision: int) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    threads = read_thread(draft_id)
    current = next((item for item in threads if item["revision"] == revision), None)
    history = [msg for row in threads for msg in (row.get("messages") or [])]
    return dict(current["state"]) if current else {}, history


def _save_thread_state(
    draft_id: UUID,
    revision: int,
    state: dict[str, Any],
    *,
    employee_message: str | None = None,
    assistant_reply: str | None = None,
) -> None:
    new_messages: list[dict[str, Any]] = []
    if employee_message:
        new_messages.append(DraftMessage(role="employee", content=employee_message[:1500]).model_dump())
    if assistant_reply:
        new_messages.append(DraftMessage(role="assistant", content=assistant_reply[:1500]).model_dump())
    with connect() as db:
        db.execute(
            """
            INSERT INTO expense_claim_policy_threads (draft_id, revision, state, messages)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (draft_id, revision) DO UPDATE SET
                state = EXCLUDED.state,
                messages = expense_claim_policy_threads.messages || EXCLUDED.messages
            """,
            (draft_id, revision, Jsonb(state), Jsonb(new_messages)),
        )


def _persist_draft_fields(
    draft_id: UUID,
    revision: int,
    *,
    claimed_paise: int | None = None,
    category: str | None = None,
    description: str | None = None,
    branch_id: int | None = None,
) -> DraftResponse:
    with connect() as db:
        row = db.execute(
            """
            UPDATE expense_claim_drafts SET
                claimed_paise = COALESCE(%s, claimed_paise),
                category = COALESCE(%s, category),
                description = COALESCE(%s, description),
                branch_id = COALESCE(%s, branch_id),
                updated_at = now()
            WHERE id = %s AND revision = %s
            RETURNING *
            """,
            (claimed_paise, category, description, branch_id, draft_id, revision),
        ).fetchone()
        if row is None:
            raise DraftConflict("The draft changed in another request. Reload and try again.")
        state = DraftState.model_validate(row)
        return draft_response(state, read_messages(db, state.id))


def reserve_creation(draft: DraftResponse) -> bool:
    with connect() as db:
        active = db.execute(
            "SELECT revision FROM expense_claim_drafts WHERE id = %s FOR UPDATE", (draft.id,)
        ).fetchone()
        if not active or active["revision"] != draft.revision:
            raise DraftConflict("The draft changed. Review it before creating the claim.")
        return db.execute(
            """UPDATE expense_claim_policy_threads
               SET state = state || %s
               WHERE draft_id = %s AND revision = %s AND (
                   NOT (state ? 'creation')
                   OR state->'creation'->>'message' = 'Expense Backend request failed: All connection attempts failed'
               )""",
            (Jsonb({"creation": {"message": "A claim creation attempt is already recorded. Check the Opera claim status before retrying."}}),
             draft.id, draft.revision),
        ).rowcount == 1


def store_creation(draft: DraftResponse, result: ClaimMutationToolResult, message: str) -> None:
    with connect() as db:
        db.execute(
            """UPDATE expense_claim_policy_threads SET state = state || %s
               WHERE draft_id = %s AND revision = %s""",
            (Jsonb({"creation": {"claim_id": result.claim_id, "message": message}}), draft.id, draft.revision),
        )
