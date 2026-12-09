"""Typed Pydantic output schemas with LLM-friendly descriptions for MCP Database Tools."""
from __future__ import annotations

from datetime import date
from pydantic import BaseModel, Field


class LineItemDetail(BaseModel):
    id: int = Field(..., description="Line item primary key ID")
    expense_group: str = Field(..., description="High-level expense group")
    expense_type: str = Field(..., description="Specific expense type name from expense_master")
    line_item: str = Field(..., description="Line item description")
    quantity: int = Field(..., description="Item quantity")
    line_item_amount: float | None = Field(default=None, description="Line item amount in INR")
    vendor_id: int | None = Field(default=None, description="Vendor ID if vendor is linked")
    vendor_type: str | None = Field(default=None, description="Vendor category/type")


class AttachmentDetail(BaseModel):
    bucket: str = Field(..., description="Object storage bucket name")
    path: str = Field(..., description="Base folder path in object storage")
    bill: str | None = Field(default=None, description="Bill document file key")
    voucher: str | None = Field(default=None, description="Voucher file key")
    conveyance_statement: str | None = Field(default=None, description="Conveyance statement file key")
    expense_summary: str | None = Field(default=None, description="Expense summary file key")
    erf_form_file: str | None = Field(default=None, description="Optional ERF form file key")
    cancel_cheque: str | None = Field(default=None, description="Optional cancelled cheque file key")


class ClaimDetailsResult(BaseModel):
    found: bool = Field(..., description="True if an active claim with claim_id exists")
    claim_id: int = Field(..., description="Claim ID queried")
    expense_claim_number: str | None = Field(default=None, description="Human-readable claim number (e.g. EXP-...)")
    branch_id: int | None = Field(default=None, description="Branch ID where claim was raised")
    bill_date: date | None = Field(default=None, description="Invoice/bill date")
    bill_number: str | None = Field(default=None, description="Vendor bill/invoice number")
    bill_amount: float | None = Field(default=None, description="Total bill amount in INR")
    status: str | None = Field(default=None, description="Current claim status (e.g. draft, submitted, approved, rejected)")
    sub_status: str | None = Field(default=None, description="Optional sub-status (e.g. budget_exceeded)")
    next_approval_role: str | None = Field(default=None, description="Next approver role ID")
    employee_name: str | None = Field(default=None, description="Employee full name")
    employee_code: str | None = Field(default=None, description="Employee code")
    line_items: list[LineItemDetail] = Field(default_factory=list, description="Active expense line items")
    attachments: list[AttachmentDetail] = Field(default_factory=list, description="Active supporting attachments")


class DuplicateMatch(BaseModel):
    id: int = Field(..., description="Matching claim ID")
    expense_claim_number: str | None = Field(default=None, description="Matching claim number")
    expense_claim_status: str | None = Field(default=None, description="Current status of the matching claim")


class DuplicateCheckResult(BaseModel):
    is_duplicate: bool = Field(..., description="True if an active claim matches branch_id + bill_number + bill_date")
    is_near_duplicate: bool = Field(default=False, description="True if an active claim matches branch_id + bill_date + bill_amount")
    matches: list[DuplicateMatch] = Field(default_factory=list, description="Matching active claims")
    reason: str = Field(..., description="Human-readable explanation of the duplicate check outcome")


class ApprovalLevel(BaseModel):
    approval_level: int = Field(..., description="Sequential approval step (1, 2, ...)")
    approver_role_id: str = Field(..., description="Role ID required to approve at this level")


class ExpensePolicyResult(BaseModel):
    found: bool = Field(..., description="True if expense_type exists in expense_master")
    expense_id: int | None = Field(default=None, description="Expense master ID")
    expense_name: str = Field(..., description="Expense type name")
    expense_category: str | None = Field(default=None, description="Expense category")
    budget_type: str | None = Field(default=None, description="Budget tracking type (e.g. monthly, annual)")
    initiator_role_id: str | None = Field(default=None, description="Role allowed to initiate this expense")
    is_vendor_required: bool = Field(default=False, description="True if a vendor must be specified on line items")
    budget_exception_role_id: int | None = Field(default=None, description="Escalation role ID when budget is exceeded")
    branch_id: int | None = Field(default=None, description="Branch ID for budget lookup")
    branch_name: str | None = Field(default=None, description="Branch name from opera_branch")
    fiscal_year: str | None = Field(default=None, description="Fiscal year (e.g. '2025-2026')")
    month: str | None = Field(default=None, description="Budget month (1-12)")
    allocated_amount: float | None = Field(default=None, description="Allocated budget in INR")
    utilized_amount: float | None = Field(default=None, description="Already utilized budget in INR")
    remaining_amount: float | None = Field(default=None, description="Remaining available budget in INR")
    approval_workflow: list[ApprovalLevel] = Field(default_factory=list, description="Ordered approval levels for this expense")


class ClaimStatusToolResult(BaseModel):
    ok: bool = Field(..., description="True if the backend call succeeded")
    claim_id: int = Field(..., description="Claim ID queried")
    status: str | None = Field(default=None, description="Claim status from opera_expense_claim")
    derived_status: str | None = Field(default=None, description="Derived workflow status from vw_expense_next_action")
    current_approval_level: int | None = Field(default=None, description="Current approval level")
    next_approver_role_id: str | None = Field(default=None, description="Next approver role ID")
    pending_role_name: str | None = Field(default=None, description="Human-readable pending approver role name")
    budget_exceeded: bool = Field(default=False, description="True if claim exceeds allocated branch budget")
    trace_id: str | None = Field(default=None, description="Correlation trace ID for this request")
    error_code: str | None = Field(default=None, description="Machine-readable error code when ok=False")
    error_message: str | None = Field(default=None, description="Actionable error message for the agent when ok=False")


class ClaimMutationToolResult(BaseModel):
    ok: bool = Field(..., description="True if the backend mutation succeeded")
    claim_id: int | None = Field(default=None, description="Claim ID targeted or newly created")
    expense_claim_number: str | None = Field(default=None, description="Human-readable claim number")
    status: str | None = Field(default=None, description="Updated claim status")
    sub_status: str | None = Field(default=None, description="Updated claim sub-status")
    budget_exceeded: bool = Field(default=False, description="True if claim exceeds allocated branch budget")
    next_approval_role: str | None = Field(default=None, description="Next approver role ID")
    findings: list[str] = Field(default_factory=list, description="Deterministic policy findings if any")
    trace_id: str | None = Field(default=None, description="Correlation trace ID for this request")
    error_code: str | None = Field(default=None, description="Machine-readable error code when ok=False")
    error_message: str | None = Field(default=None, description="Actionable error message for the agent when ok=False")

class PolicyOption(BaseModel):
    id: int
    name: str


class PolicyOptions(BaseModel):
    expenses: list[PolicyOption]
    branches: list[PolicyOption]
