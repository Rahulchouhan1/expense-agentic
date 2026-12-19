"""Validate and execute Opera claim operations within MCP database transactions."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable, TypeVar
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from apps.api.flow_debug import pause_flow
from apps.mcp import claim_queries
from apps.mcp.config import get_read_only_session, get_write_session
from apps.mcp.db_queries import fetch_expense_policy
from apps.mcp.schemas import (
    ClaimMutationToolResult,
    ClaimStatusToolResult,
    CreateClaimRequest,
    UpdateClaimRequest,
)
from packages.domain.rules import exceeds_budget, fiscal_year_for, validate_claim_creation


class DuplicateClaimError(Exception):
    """Raised when an active claim already exists for the same bill."""

    def __init__(self, existing_claim_id: int) -> None:
        self.existing_claim_id = existing_claim_id
        super().__init__(f"Duplicate claim already exists (id={existing_claim_id}).")


class ClaimNotFoundError(Exception):
    """Raised when a requested claim ID does not exist."""


class InvalidClaimStateError(Exception):
    """Raised when a state transition is not allowed from the current state."""


def create_claim(session: Session, payload: CreateClaimRequest) -> ClaimMutationToolResult:
    """Validate deterministic rules, check duplicates & budget, and persist claim atomically."""
    today_utc = datetime.now(timezone.utc).date()
    findings = validate_claim_creation(
        bill_date=payload.bill_date,
        bill_amount_inr=payload.bill_amount,
        line_item_amounts_inr=[item.line_item_amount for item in payload.line_items],
        attached_documents=payload.attachments.present_document_names(),
        as_of=today_utc,
    )

    duplicate_id = claim_queries.find_duplicate_claim(
        session,
        branch_id=payload.branch_id,
        bill_number=payload.bill_number,
        bill_date=payload.bill_date,
    )
    if duplicate_id is not None:
        raise DuplicateClaimError(duplicate_id)

    policy = fetch_expense_policy(
        session,
        expense_type=payload.line_items[0].expense_type,
        branch_id=payload.branch_id,
        fiscal_year=fiscal_year_for(payload.expense_claim_year, payload.expense_claim_month),
        month=payload.expense_claim_month,
    )
    budget_exceeded = policy.found and exceeds_budget(payload.bill_amount, policy.remaining_amount)
    next_approval_role = None
    if policy.found:
        if budget_exceeded and policy.budget_exception_role_id is not None:
            next_approval_role = str(policy.budget_exception_role_id)
        elif policy.approval_workflow:
            next_approval_role = policy.approval_workflow[0].approver_role_id

    status = "needs_fix" if findings else "draft"
    sub_status = "budget_exceeded" if budget_exceeded else None

    pause_flow("backend_before_save")
    claim_id, claim_number = claim_queries.create_claim_atomic(
        session,
        payload,
        status=status,
        sub_status=sub_status,
        next_approval_role=next_approval_role,
    )

    pause_flow("backend_saved")
    return ClaimMutationToolResult(
        ok=True,
        claim_id=claim_id,
        expense_claim_number=claim_number,
        status=status,
        sub_status=sub_status,
        budget_exceeded=budget_exceeded,
        next_approval_role=next_approval_role,
        findings=findings,
    )


def get_claim_status(session: Session, claim_id: int) -> ClaimStatusToolResult:
    """Return current status and next approval action for a claim."""
    row = claim_queries.get_claim_status_from_view(session, claim_id)
    if row is None:
        raise ClaimNotFoundError(f"Claim {claim_id} not found.")
    return ClaimStatusToolResult(ok=True, **row)


def _to_claim_response(row: dict) -> ClaimMutationToolResult:
    return ClaimMutationToolResult(
        ok=True,
        claim_id=row["id"],
        expense_claim_number=row["expense_claim_number"] or "",
        status=row["expense_claim_status"],
        sub_status=row["expense_claim_sub_status"],
        next_approval_role=row["next_approval_role"],
    )


def submit_claim(session: Session, claim_id: int, actor: str) -> ClaimMutationToolResult:
    """Transition a draft claim to submitted/pending_approval idempotently."""
    existing = claim_queries.get_claim_by_id(session, claim_id)
    if existing is None:
        raise ClaimNotFoundError(f"Claim {claim_id} not found.")

    current_status = existing["expense_claim_status"]
    if current_status == "submitted":
        return _to_claim_response(existing)
    if current_status != "draft":
        raise InvalidClaimStateError(f"Cannot submit claim in status '{current_status}'.")

    updated = claim_queries.transition_claim_status(
        session,
        claim_id=claim_id,
        new_status="submitted",
        actor=actor,
        action="submitted",
    )
    if updated is None:
        raise ClaimNotFoundError(f"Claim {claim_id} not found.")
    return _to_claim_response(updated)


def update_claim(session: Session, claim_id: int, payload: UpdateClaimRequest) -> ClaimMutationToolResult:
    """Update editable fields on a draft or needs_fix claim."""
    existing = claim_queries.get_claim_by_id(session, claim_id)
    if existing is None:
        raise ClaimNotFoundError(f"Claim {claim_id} not found.")
    if existing["expense_claim_status"] not in ("draft", "needs_fix"):
        raise InvalidClaimStateError(
            f"Cannot update claim in status '{existing['expense_claim_status']}'."
        )

    updated = claim_queries.update_claim_fields(session, claim_id, payload)
    if updated is None:
        raise ClaimNotFoundError(f"Claim {claim_id} not found.")
    return _to_claim_response(updated)


Result = TypeVar("Result", ClaimMutationToolResult, ClaimStatusToolResult)


def execute_claim_operation(
    operation: Callable[..., Result],
    result_type: type[Result],
    *,
    claim_id: int | None = None,
    trace_id: str | None = None,
    read_only: bool = False,
) -> Result:
    trace_id = trace_id or str(uuid4())
    session_context = get_read_only_session if read_only else get_write_session
    try:
        with session_context() as session:
            response = operation(session)
        return response.model_copy(update={"trace_id": trace_id})
    except ClaimNotFoundError as exc:
        code, message = "not_found", str(exc)
    except (DuplicateClaimError, InvalidClaimStateError) as exc:
        code, message = "conflict", str(exc)
    except (SQLAlchemyError, RuntimeError):
        code, message = "database_error", "Claim database operation failed. Verify the claim state before retrying."
    return result_type(ok=False, claim_id=claim_id, trace_id=trace_id, error_code=code, error_message=message)
