"""Read-only SQL queries for MCP Database Tools and API read endpoints.

Called by:
  - apps/mcp/server.py (MCP read tools)
  - apps/api/repositories/claims_repo.py & policy_repo.py (Opera backend reuses the same queries)
All functions accept a SQLAlchemy Session and perform SELECT queries only.
"""
from __future__ import annotations

from datetime import date
from sqlalchemy import text
from sqlalchemy.orm import Session

from apps.mcp.schemas import (
    ApprovalLevel,
    AttachmentDetail,
    ClaimDetailsResult,
    DuplicateCheckResult,
    DuplicateMatch,
    ExpensePolicyResult,
    PolicyOptions,
    LineItemDetail,
)


class ScopeViolationError(PermissionError):
    """Raised when a tool call attempts to access a claim outside its authorized scope."""


def fetch_claim_details(
    session: Session,
    claim_id: int,
    *,
    authorized_claim_id: int | None = None,
) -> ClaimDetailsResult:
    """Fetch claim header, active line items, and active attachments."""
    if authorized_claim_id is not None and claim_id != authorized_claim_id:
        raise ScopeViolationError(
            f"Access denied for claim {claim_id}; server is scoped to claim {authorized_claim_id}."
        )

    header = session.execute(
        text(
            """
            SELECT
                id, expense_claim_number, branch_id, bill_date, bill_number,
                bill_amount, expense_claim_status, expense_claim_sub_status,
                next_approval_role, employee_name, employee_code
            FROM opera_expense_claim
            WHERE id = :claim_id AND COALESCE(is_active, true) = true
            LIMIT 1
            """
        ),
        {"claim_id": claim_id},
    ).mappings().first()

    if not header:
        return ClaimDetailsResult(found=False, claim_id=claim_id)

    item_rows = session.execute(
        text(
            """
            SELECT
                id, expense_group, expense_type, line_item, quantity,
                line_item_amount, vendor_id, vendor_type
            FROM opera_expense_claim_line_items
            WHERE expense_claim_id = :claim_id AND COALESCE(is_active, true) = true
            ORDER BY id ASC
            """
        ),
        {"claim_id": claim_id},
    ).mappings().all()

    att_rows = session.execute(
        text(
            """
            SELECT
                bucket, path, bill, voucher, conveyance_statement,
                expense_summary, erf_form_file, cancel_cheque
            FROM opera_expense_claim_attachments
            WHERE expense_claim_id = :claim_id AND COALESCE(is_active, true) = true
            ORDER BY id ASC
            """
        ),
        {"claim_id": claim_id},
    ).mappings().all()

    return ClaimDetailsResult(
        found=True,
        claim_id=int(header["id"]),
        expense_claim_number=header["expense_claim_number"],
        branch_id=header["branch_id"],
        bill_date=header["bill_date"],
        bill_number=header["bill_number"],
        bill_amount=header["bill_amount"],
        status=header["expense_claim_status"],
        sub_status=header["expense_claim_sub_status"],
        next_approval_role=header["next_approval_role"],
        employee_name=header["employee_name"],
        employee_code=header["employee_code"],
        line_items=[LineItemDetail(**dict(r)) for r in item_rows],
        attachments=[AttachmentDetail(**dict(r)) for r in att_rows],
    )


def check_claim_duplicate(
    session: Session,
    *,
    branch_id: int,
    bill_number: str,
    bill_date: date,
    bill_amount: float | None = None,
) -> DuplicateCheckResult:
    """Check for exact (branch_id, bill_number, bill_date) or near-duplicate claims."""
    exact_rows = session.execute(
        text(
            """
            SELECT id, expense_claim_number, expense_claim_status
            FROM opera_expense_claim
            WHERE branch_id = :branch_id
              AND bill_number = :bill_number
              AND bill_date = :bill_date
              AND COALESCE(is_active, true) = true
            ORDER BY id DESC
            LIMIT 10
            """
        ),
        {"branch_id": branch_id, "bill_number": bill_number, "bill_date": bill_date},
    ).mappings().all()

    if exact_rows:
        return DuplicateCheckResult(
            is_duplicate=True,
            is_near_duplicate=False,
            matches=[DuplicateMatch(**dict(r)) for r in exact_rows],
            reason="Exact match on branch_id, bill_number, and bill_date.",
        )

    if bill_amount is not None:
        near_rows = session.execute(
            text(
                """
                SELECT id, expense_claim_number, expense_claim_status
                FROM opera_expense_claim
                WHERE branch_id = :branch_id
                  AND bill_date = :bill_date
                  AND bill_amount = :bill_amount
                  AND COALESCE(is_active, true) = true
                ORDER BY id DESC
                LIMIT 10
                """
            ),
            {"branch_id": branch_id, "bill_date": bill_date, "bill_amount": bill_amount},
        ).mappings().all()
        if near_rows:
            return DuplicateCheckResult(
                is_duplicate=False,
                is_near_duplicate=True,
                matches=[DuplicateMatch(**dict(r)) for r in near_rows],
                reason="Near-duplicate match on branch_id, bill_date, and bill_amount.",
            )

    return DuplicateCheckResult(
        is_duplicate=False,
        is_near_duplicate=False,
        reason="No duplicate claim found.",
    )


def fetch_expense_policy(
    session: Session,
    *,
    expense_type: str,
    branch_id: int,
    fiscal_year: str,
    month: int | str,
) -> ExpensePolicyResult:
    """Fetch expense_master policy, active branch budget (with branch_name), and approval workflow."""
    master = session.execute(
        text(
            """
            SELECT
                expense_id, expense_name, expense_category, budget_type,
                initiator_role_id, is_vendor_required, budget_exception_role_id
            FROM expense_master
            WHERE expense_name = :expense_type
            LIMIT 1
            """
        ),
        {"expense_type": expense_type},
    ).mappings().first()

    if not master:
        return ExpensePolicyResult(found=False, expense_name=expense_type)

    expense_id = int(master["expense_id"])
    month_str = str(month)

    budget = session.execute(
        text(
            """
            SELECT
                eb.branch_id,
                ob.branch_name,
                eb.allocated_amount,
                COALESCE(eb.utilized_amount, 0) AS utilized_amount
            FROM expense_budgets eb
            LEFT JOIN opera_branch ob
                ON eb.branch_id = ob.id
            WHERE eb.expense_id = :expense_id
              AND eb.branch_id = :branch_id
              AND eb.fiscal_year = :fiscal_year
              AND (eb.month IS NULL OR eb.month = :month_str)
              AND eb.is_active = true
            ORDER BY eb.month IS NULL
            LIMIT 1
            """
        ),
        {
            "expense_id": expense_id,
            "branch_id": branch_id,
            "fiscal_year": fiscal_year,
            "month_str": month_str,
        },
    ).mappings().first()

    workflow_rows = session.execute(
        text(
            """
            SELECT approval_level, approver_role_id
            FROM expense_approval_workflow
            WHERE expense_id = :expense_id
              AND approval_level IS NOT NULL
              AND approver_role_id IS NOT NULL
            ORDER BY approval_level ASC
            """
        ),
        {"expense_id": expense_id},
    ).mappings().all()

    allocated = float(budget["allocated_amount"]) if budget and budget["allocated_amount"] is not None else None
    utilized = float(budget["utilized_amount"]) if budget and budget["utilized_amount"] is not None else None
    remaining = (allocated - utilized) if (allocated is not None and utilized is not None) else None

    return ExpensePolicyResult(
        found=True,
        expense_id=expense_id,
        expense_name=master["expense_name"],
        expense_category=master["expense_category"],
        budget_type=master["budget_type"],
        initiator_role_id=master["initiator_role_id"],
        is_vendor_required=bool(master["is_vendor_required"]),
        budget_exception_role_id=master["budget_exception_role_id"],
        branch_id=branch_id,
        branch_name=budget["branch_name"] if budget else None,
        fiscal_year=fiscal_year,
        month=month_str,
        allocated_amount=allocated,
        utilized_amount=utilized,
        remaining_amount=remaining,
        approval_workflow=[
            ApprovalLevel(
                approval_level=int(r["approval_level"]),
                approver_role_id=str(r["approver_role_id"]),
            )
            for r in workflow_rows
        ],
    )

# Returns active expense types (expense_master) and active branches (opera_branch) for dropdowns & LLM matching
def list_policy_options(session: Session) -> PolicyOptions:
    expenses = session.execute(text("""
        SELECT expense_id AS id, expense_name AS name FROM expense_master
        WHERE NULLIF(TRIM(expense_name), '') IS NOT NULL
        ORDER BY expense_name, expense_id
    """)).mappings().all()
    branches = session.execute(text("""
        SELECT id, branch_name AS name FROM opera_branch
        WHERE is_active IS TRUE AND NULLIF(TRIM(branch_name), '') IS NOT NULL
        ORDER BY branch_name, id
    """)).mappings().all()
    return PolicyOptions.model_validate({"expenses": expenses, "branches": branches})
