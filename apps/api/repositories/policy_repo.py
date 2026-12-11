"""Repository for expense policy, budget evaluation, and status views.

Called by:
  - apps/api/policy_review.py (uses fiscal_year_for)
  - apps/api/services/claim_service.py (evaluates budget/approver on create & reads status view)
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

from apps.mcp.db_queries import fetch_expense_policy


def fiscal_year_for(year: int, month: int) -> str:
    """Format calendar year and month into Indian fiscal year string (e.g. '2025-2026')."""
    start_year = year - 1 if month < 4 else year
    return f"{start_year}-{start_year + 1}"


def evaluate_budget_and_approver(
    session: Session,
    *,
    branch_id: int,
    expense_type: str,
    bill_amount: float,
    month: int,
    year: int,
) -> tuple[bool, str | None]:
    """Check whether bill_amount exceeds active budget and resolve next approver role."""
    policy = fetch_expense_policy(
        session,
        expense_type=expense_type,
        branch_id=branch_id,
        fiscal_year=fiscal_year_for(year, month),
        month=month,
    )
    if not policy.found:
        return False, None

    budget_exceeded = (
        policy.remaining_amount is not None and bill_amount > policy.remaining_amount
    )
    if budget_exceeded and policy.budget_exception_role_id is not None:
        return True, str(policy.budget_exception_role_id)

    first_approver = policy.approval_workflow[0].approver_role_id if policy.approval_workflow else None
    return budget_exceeded, first_approver


def get_claim_status_from_view(session: Session, claim_id: int) -> dict | None:
    """Fetch claim status and next action details from vw_expense_next_action."""
    row = session.execute(
        text(
            """
            SELECT
                c.id AS claim_id,
                c.expense_claim_status AS status,
                v.derived_status,
                v.current_approval_level,
                v.next_approver_role_id,
                v.pending_role_name,
                COALESCE(v.budget_exceeded, false) AS budget_exceeded
            FROM opera_expense_claim c
            LEFT JOIN vw_expense_next_action v
                ON v.expense_claim_id = c.id
            WHERE c.id = :claim_id AND COALESCE(c.is_active, true) = true
            LIMIT 1
            """
        ),
        {"claim_id": claim_id},
    ).mappings().first()
    return dict(row) if row else None
