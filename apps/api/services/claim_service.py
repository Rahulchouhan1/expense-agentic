"""Use-case orchestration for expense claim creation, status, submit, and update.

Called by: apps/api/routes/claims.py (port 8001)
Calls:
  - packages/domain/rules.py:validate_claim_creation() (deterministic rules)
  - apps/api/repositories/claims_repo.py (duplicate check + atomic SQL inserts)
  - apps/api/repositories/policy_repo.py (budget check + next approver role)
"""
from __future__ import annotations

from datetime import datetime, timezone
from sqlalchemy.orm import Session

from apps.api.flow_debug import pause_flow
from apps.api.repositories import claims_repo, policy_repo
from apps.api.schemas.claims import (
    ClaimResponse,
    ClaimStatusResponse,
    CreateClaimRequest,
    UpdateClaimRequest,
)
from packages.domain.rules import validate_claim_creation


class DuplicateClaimError(Exception):
    """Raised when an active claim already exists for the same bill."""

    def __init__(self, existing_claim_id: int) -> None:
        self.existing_claim_id = existing_claim_id
        super().__init__(f"Duplicate claim already exists (id={existing_claim_id}).")


class ClaimNotFoundError(Exception):
    """Raised when a requested claim ID does not exist."""


class InvalidClaimStateError(Exception):
    """Raised when a state transition is not allowed from the current state."""


def create_claim(session: Session, payload: CreateClaimRequest) -> ClaimResponse:
    """Validate deterministic rules, check duplicates & budget, and persist claim atomically."""
    # Step 1: Pure deterministic validation (bill date, amount sum, attached docs)
    today_utc = datetime.now(timezone.utc).date()
    findings = validate_claim_creation(
        bill_date=payload.bill_date,
        bill_amount_inr=payload.bill_amount,
        line_item_amounts_inr=[item.line_item_amount for item in payload.line_items],
        attached_documents=payload.attachments.present_document_names(),
        as_of=today_utc,
    )

    # Step 2: Refuse if an active claim with the same branch + bill_number + bill_date already exists
    duplicate_id = claims_repo.find_duplicate_claim(
        session,
        branch_id=payload.branch_id,
        bill_number=payload.bill_number,
        bill_date=payload.bill_date,
    )
    if duplicate_id is not None:
        raise DuplicateClaimError(duplicate_id)

    # Step 3: Evaluate remaining branch budget & find the first approver role
    primary_expense_type = payload.line_items[0].expense_type
    budget_exceeded, next_approval_role = policy_repo.evaluate_budget_and_approver(
        session,
        branch_id=payload.branch_id,
        expense_type=primary_expense_type,
        bill_amount=payload.bill_amount,
        month=payload.expense_claim_month,
        year=payload.expense_claim_year,
    )

    # Step 4: Set initial claim status ("needs_fix" if rule findings exist, else "draft") and save atomically
    status = "needs_fix" if findings else "draft"
    sub_status = "budget_exceeded" if budget_exceeded else None

    pause_flow("backend_before_save")
    claim_id, claim_number = claims_repo.create_claim_atomic(
        session,
        payload,
        status=status,
        sub_status=sub_status,
        next_approval_role=next_approval_role,
    )

    pause_flow("backend_saved")
    return ClaimResponse(
        claim_id=claim_id,
        expense_claim_number=claim_number,
        status=status,
        sub_status=sub_status,
        budget_exceeded=budget_exceeded,
        next_approval_role=next_approval_role,
        findings=findings,
    )


def get_claim_status(session: Session, claim_id: int) -> ClaimStatusResponse:
    """Return current status and next approval action for a claim."""
    row = policy_repo.get_claim_status_from_view(session, claim_id)
    if row is None:
        raise ClaimNotFoundError(f"Claim {claim_id} not found.")
    return ClaimStatusResponse(**row)


def _to_claim_response(row: dict) -> ClaimResponse:
    return ClaimResponse(
        claim_id=row["id"],
        expense_claim_number=row["expense_claim_number"] or "",
        status=row["expense_claim_status"],
        sub_status=row["expense_claim_sub_status"],
        next_approval_role=row["next_approval_role"],
    )


def submit_claim(session: Session, claim_id: int, actor: str) -> ClaimResponse:
    """Transition a draft claim to submitted/pending_approval idempotently."""
    existing = claims_repo.get_claim_by_id(session, claim_id)
    if existing is None:
        raise ClaimNotFoundError(f"Claim {claim_id} not found.")

    current_status = existing["expense_claim_status"]
    if current_status == "submitted":
        return _to_claim_response(existing)
    if current_status != "draft":
        raise InvalidClaimStateError(f"Cannot submit claim in status '{current_status}'.")

    updated = claims_repo.transition_claim_status(
        session,
        claim_id=claim_id,
        new_status="submitted",
        actor=actor,
        action="submitted",
    )
    if updated is None:
        raise ClaimNotFoundError(f"Claim {claim_id} not found.")
    return _to_claim_response(updated)


def update_claim(session: Session, claim_id: int, payload: UpdateClaimRequest) -> ClaimResponse:
    """Update editable fields on a draft or needs_fix claim."""
    existing = claims_repo.get_claim_by_id(session, claim_id)
    if existing is None:
        raise ClaimNotFoundError(f"Claim {claim_id} not found.")
    if existing["expense_claim_status"] not in ("draft", "needs_fix"):
        raise InvalidClaimStateError(
            f"Cannot update claim in status '{existing['expense_claim_status']}'."
        )

    updated = claims_repo.update_claim_fields(session, claim_id, payload)
    if updated is None:
        raise ClaimNotFoundError(f"Claim {claim_id} not found.")
    return _to_claim_response(updated)
