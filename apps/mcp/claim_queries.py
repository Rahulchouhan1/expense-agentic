"""Opera claim SQL: creation, updates, audit history and approval status."""
from __future__ import annotations

from datetime import date, datetime, timezone
from sqlalchemy import text
from sqlalchemy.orm import Session

from apps.mcp.schemas import CreateClaimRequest, UpdateClaimRequest
from apps.mcp.db_queries import check_claim_duplicate


def find_duplicate_claim(
    session: Session,
    *,
    branch_id: int,
    bill_number: str,
    bill_date: date,
) -> int | None:
    """Return an existing active claim ID if (branch_id, bill_number, bill_date) already exists."""
    result = check_claim_duplicate(
        session,
        branch_id=branch_id,
        bill_number=bill_number,
        bill_date=bill_date,
    )
    return result.matches[0].id if result.is_duplicate and result.matches else None


def create_claim_atomic(
    session: Session,
    payload: CreateClaimRequest,
    *,
    status: str,
    sub_status: str | None,
    next_approval_role: str | None,
) -> tuple[int, str]:
    """Insert claim header, line items, attachments, and history in one transaction."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    claim_row = session.execute(
        text(
            """
            INSERT INTO opera_expense_claim (
                branch_id, bill_date, bill_number, bill_amount,
                expense_claim_status, expense_claim_sub_status, remarks,
                created_by, is_active, created_on,
                expense_claim_month, expense_claim_year,
                staff_id, employee_name, employee_code, designation,
                created_by_role, next_approval_role, state
            ) VALUES (
                :branch_id, :bill_date, :bill_number, :bill_amount,
                :status, :sub_status, :remarks,
                :created_by, true, :now,
                :month, :year,
                :staff_id, :employee_name, :employee_code, :designation,
                :created_by_role, :next_approval_role, :status
            )
            RETURNING id
            """
        ),
        {
            "branch_id": payload.branch_id,
            "bill_date": payload.bill_date,
            "bill_number": payload.bill_number,
            "bill_amount": payload.bill_amount,
            "status": status,
            "sub_status": sub_status,
            "remarks": payload.remarks,
            "created_by": payload.created_by,
            "now": now,
            "month": payload.expense_claim_month,
            "year": payload.expense_claim_year,
            "staff_id": payload.staff_id,
            "employee_name": payload.employee_name,
            "employee_code": payload.employee_code,
            "designation": payload.designation,
            "created_by_role": payload.created_by_role,
            "next_approval_role": next_approval_role,
        },
    ).one()
    claim_id = int(claim_row[0])
    claim_number = f"EXP-{payload.expense_claim_year}-{payload.expense_claim_month:02d}-{claim_id:06d}"

    session.execute(
        text(
            """
            UPDATE opera_expense_claim
            SET expense_claim_number = :claim_number
            WHERE id = :claim_id
            """
        ),
        {"claim_number": claim_number, "claim_id": claim_id},
    )

    for item in payload.line_items:
        session.execute(
            text(
                """
                INSERT INTO opera_expense_claim_line_items (
                    expense_claim_id, expense_group, expense_type, line_item,
                    quantity, line_item_amount, created_by, is_active, created_on,
                    vendor_id, vendor_type
                ) VALUES (
                    :claim_id, :expense_group, :expense_type, :line_item,
                    :quantity, :line_item_amount, :created_by, true, :now,
                    :vendor_id, :vendor_type
                )
                """
            ),
            {
                "claim_id": claim_id,
                "expense_group": item.expense_group,
                "expense_type": item.expense_type,
                "line_item": item.line_item,
                "quantity": item.quantity,
                "line_item_amount": item.line_item_amount,
                "created_by": payload.created_by,
                "now": now,
                "vendor_id": item.vendor_id,
                "vendor_type": item.vendor_type,
            },
        )

    att = payload.attachments
    session.execute(
        text(
            """
            INSERT INTO opera_expense_claim_attachments (
                expense_claim_id, bucket, path, bill, voucher,
                conveyance_statement, expense_summary, erf_form_file, cancel_cheque,
                created_by, is_active, created_on
            ) VALUES (
                :claim_id, :bucket, :path, :bill, :voucher,
                :conveyance_statement, :expense_summary, :erf_form_file, :cancel_cheque,
                :created_by, true, :now
            )
            """
        ),
        {
            "claim_id": claim_id,
            "bucket": att.bucket,
            "path": att.path,
            "bill": att.bill,
            "voucher": att.voucher,
            "conveyance_statement": att.conveyance_statement,
            "expense_summary": att.expense_summary,
            "erf_form_file": att.erf_form_file,
            "cancel_cheque": att.cancel_cheque,
            "created_by": payload.created_by,
            "now": now,
        },
    )

    insert_history(
        session,
        claim_id=claim_id,
        branch_id=payload.branch_id,
        status=status,
        sub_status=sub_status,
        action="created",
        remarks=payload.remarks,
        actor=payload.created_by,
    )
    return claim_id, claim_number


def insert_history(
    session: Session,
    *,
    claim_id: int,
    branch_id: int | None,
    status: str,
    sub_status: str | None,
    action: str,
    remarks: str | None,
    actor: str,
) -> None:
    """Append an audit row to opera_expense_claim_history."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    session.execute(
        text(
            """
            INSERT INTO opera_expense_claim_history (
                expense_claim_id, branch_id, expense_claim_status,
                expense_claim_sub_status, action, remarks,
                created_by, is_active, created_on
            ) VALUES (
                :claim_id, :branch_id, :status,
                :sub_status, :action, :remarks,
                :actor, true, :now
            )
            """
        ),
        {
            "claim_id": claim_id,
            "branch_id": branch_id,
            "status": status,
            "sub_status": sub_status,
            "action": action,
            "remarks": remarks,
            "actor": actor,
            "now": now,
        },
    )


def get_claim_by_id(session: Session, claim_id: int) -> dict | None:
    """Fetch basic claim header fields by ID."""
    row = session.execute(
        text(
            """
            SELECT id, expense_claim_number, branch_id, expense_claim_status,
                   expense_claim_sub_status, next_approval_role
            FROM opera_expense_claim
            WHERE id = :claim_id AND COALESCE(is_active, true) = true
            """
        ),
        {"claim_id": claim_id},
    ).mappings().first()
    return dict(row) if row else None


def update_claim_fields(
    session: Session,
    claim_id: int,
    payload: UpdateClaimRequest,
) -> dict | None:
    """Update editable fields on an existing claim and append history."""
    updates: list[str] = ["modified_by = :modified_by", "modified_on = :now"]
    params: dict = {
        "claim_id": claim_id,
        "modified_by": payload.modified_by,
        "now": datetime.now(timezone.utc).replace(tzinfo=None),
    }
    if payload.bill_date is not None:
        updates.append("bill_date = :bill_date")
        params["bill_date"] = payload.bill_date
    if payload.bill_number is not None:
        updates.append("bill_number = :bill_number")
        params["bill_number"] = payload.bill_number
    if payload.bill_amount is not None:
        updates.append("bill_amount = :bill_amount")
        params["bill_amount"] = payload.bill_amount
    if payload.remarks is not None:
        updates.append("remarks = :remarks")
        params["remarks"] = payload.remarks

    row = session.execute(
        text(
            f"""
            UPDATE opera_expense_claim
            SET {', '.join(updates)}
            WHERE id = :claim_id AND COALESCE(is_active, true) = true
            RETURNING id, expense_claim_number, branch_id, expense_claim_status,
                      expense_claim_sub_status, next_approval_role
            """
        ),
        params,
    ).mappings().first()
    if not row:
        return None

    insert_history(
        session,
        claim_id=claim_id,
        branch_id=row["branch_id"],
        status=row["expense_claim_status"],
        sub_status=row["expense_claim_sub_status"],
        action="updated",
        remarks=payload.remarks,
        actor=payload.modified_by,
    )
    return dict(row)


def transition_claim_status(
    session: Session,
    *,
    claim_id: int,
    new_status: str,
    actor: str,
    action: str,
) -> dict | None:
    """Update claim status and record history."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    row = session.execute(
        text(
            """
            UPDATE opera_expense_claim
            SET expense_claim_status = :new_status,
                state = :new_status,
                modified_by = :actor,
                modified_on = :now
            WHERE id = :claim_id AND COALESCE(is_active, true) = true
            RETURNING id, expense_claim_number, branch_id, expense_claim_status,
                      expense_claim_sub_status, next_approval_role
            """
        ),
        {"claim_id": claim_id, "new_status": new_status, "actor": actor, "now": now},
    ).mappings().first()
    if not row:
        return None

    insert_history(
        session,
        claim_id=claim_id,
        branch_id=row["branch_id"],
        status=new_status,
        sub_status=row["expense_claim_sub_status"],
        action=action,
        remarks=None,
        actor=actor,
    )
    return dict(row)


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
