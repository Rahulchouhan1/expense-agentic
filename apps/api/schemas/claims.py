"""Pydantic v2 request and response contracts for Expense Claim APIs (Opera Backend :8001).

Shared between:
  - apps/api/claim_threads.py (builds CreateClaimRequest when preparing claim creation)
  - apps/api/routes/claims.py & services/claim_service.py (validates incoming requests & shapes responses)
"""
from __future__ import annotations

from datetime import date
from pydantic import BaseModel, Field, StrictInt


class LineItemInput(BaseModel):
    expense_group: str = Field(..., min_length=1, description="Expense group category")
    expense_type: str = Field(..., min_length=1, description="Expense type from expense_master")
    line_item: str = Field(..., min_length=1, description="Line item description")
    quantity: StrictInt = Field(..., gt=0, description="Item quantity (positive integer)")
    line_item_amount: float = Field(..., gt=0, description="Amount for this line item in INR")
    vendor_id: StrictInt | None = Field(default=None, description="Optional vendor ID")
    vendor_type: str | None = Field(default=None, description="Optional vendor type")


class AttachmentInput(BaseModel):
    bucket: str = Field(..., min_length=1, description="Storage bucket name")
    path: str = Field(..., min_length=1, description="Base object path")
    bill: str | None = Field(default=None, description="Bill file key")
    voucher: str | None = Field(default=None, description="Voucher file key")
    conveyance_statement: str | None = Field(default=None, description="Conveyance statement file key")
    expense_summary: str | None = Field(default=None, description="Expense summary file key")
    erf_form_file: str | None = Field(default=None, description="Optional ERF form file key")
    cancel_cheque: str | None = Field(default=None, description="Optional cancelled cheque file key")

    def present_document_names(self) -> frozenset[str]:
        """Return set of attached document names that have non-empty file keys."""
        names = []
        for doc in ("bill", "voucher", "conveyance_statement", "expense_summary", "erf_form_file", "cancel_cheque"):
            val = getattr(self, doc)
            if val and val.strip():
                names.append(doc)
        return frozenset(names)


class CreateClaimRequest(BaseModel):
    branch_id: StrictInt = Field(..., gt=0, description="Branch ID")
    staff_id: StrictInt | None = Field(default=None, gt=0, description="Staff ID")
    employee_name: str | None = Field(default=None, description="Employee full name")
    employee_code: str | None = Field(default=None, description="Employee code")
    designation: str | None = Field(default=None, description="Employee designation")
    bill_date: date = Field(..., description="Invoice or bill date (YYYY-MM-DD)")
    bill_number: str = Field(..., min_length=1, description="Bill or invoice number")
    bill_amount: float = Field(..., gt=0, description="Total bill amount in INR")
    expense_claim_month: StrictInt = Field(..., ge=1, le=12, description="Claim month (1-12)")
    expense_claim_year: StrictInt = Field(..., ge=2020, le=2100, description="Claim year")
    created_by: str = Field(..., min_length=1, description="Creator email or user identifier")
    created_by_role: str = Field(..., min_length=1, description="Creator role")
    remarks: str | None = Field(default=None, description="Optional claim remarks")
    line_items: list[LineItemInput] = Field(..., min_length=1, description="At least one expense line item")
    attachments: AttachmentInput = Field(..., description="Supporting receipt attachments")


class ClaimResponse(BaseModel):
    claim_id: int
    expense_claim_number: str
    status: str
    sub_status: str | None = None
    budget_exceeded: bool = False
    next_approval_role: str | None = None
    findings: list[str] = Field(default_factory=list)


class ClaimStatusResponse(BaseModel):
    claim_id: int
    status: str
    derived_status: str | None = None
    current_approval_level: int | None = None
    next_approver_role_id: str | None = None
    pending_role_name: str | None = None
    budget_exceeded: bool = False


class UpdateClaimRequest(BaseModel):
    bill_date: date | None = Field(default=None, description="Updated bill date")
    bill_number: str | None = Field(default=None, min_length=1, description="Updated bill number")
    bill_amount: float | None = Field(default=None, gt=0, description="Updated total bill amount in INR")
    remarks: str | None = Field(default=None, description="Updated remarks")
    modified_by: str = Field(..., min_length=1, description="Modifier email or user identifier")
