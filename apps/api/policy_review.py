"""Deterministic policy, date, vendor, duplicate, and branch-budget checks.

Where this sits in the flow:
  Called by:
    - agent_turn.py (when the LLM invokes the run_policy_checks tool)
    - main.py (/claims/drafts/{id}/policy-check and /confirm-review)
    - claim_threads.py (prepare_creation re-verifies before creating the claim)
  Calls MCP server tools (apps/mcp/server.py) via ExpenseMCPClient:
    - get_expense_policy_options (valid expense types & branches)
    - get_expense_policy (vendor requirement + remaining branch budget)
    - check_duplicate (exact & near-duplicate active claims)
"""
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, ValidationError

from apps.api.flow_debug import pause_flow
from apps.api.claim_drafts import DraftConflict, DraftResponse
from apps.api.repositories.policy_repo import fiscal_year_for
from apps.mcp.schemas import DuplicateCheckResult, ExpensePolicyResult, PolicyOptions
from apps.worker.mcp_client import ExpenseMCPClient
from packages.domain.rules import amount_findings


class PolicyUnavailable(RuntimeError):
    pass


class PolicyInput(BaseModel):
    revision: Annotated[int, Field(ge=1)]
    expense_id: Annotated[int, Field(gt=0)]
    branch_id: Annotated[int, Field(gt=0)]
    receipt_date: date
    bill_number: Annotated[str, StringConstraints(strip_whitespace=True, max_length=250)] = ""
    confirmed_vendor: Annotated[str, StringConstraints(strip_whitespace=True, max_length=250)] = ""


class DuplicateReview(BaseModel):
    status: Literal["clear", "exact_match", "possible_match", "needs_reference", "unavailable"]
    message: str


class BudgetReview(BaseModel):
    status: Literal["within_budget", "exception_required", "pending"]
    message: str


# Compares claimed_paise against remaining branch budget for the fiscal year & month
def review_budget(policy: ExpensePolicyResult, claimed_paise: int) -> BudgetReview:
    if policy.remaining_amount is None:
        return BudgetReview(status="pending", message="No remaining budget was available for this branch and period. Budget review is pending.")
    remaining = Decimal(str(policy.remaining_amount)).quantize(Decimal("0.01"))
    amount = Decimal(claimed_paise) / 100
    if amount > remaining:
        return BudgetReview(status="exception_required", message=(
            f"The claim exceeds the remaining INR {remaining:,.2f}. Budget exception approval is required."
        ))
    return BudgetReview(status="within_budget", message=f"The claim is within the remaining budget of INR {remaining:,.2f}.")


class PolicyReview(BaseModel):
    expense_name: str | None = None
    expense_group: str | None = None
    budget: BudgetReview | None = None
    duplicate: DuplicateReview | None = None
    status: Literal["passed", "needs_correction", "pending", "escalated"]
    message: str
    vendor_required: bool = False
    correction_field: Literal["confirmed_vendor", "receipt_date", "amount"] | None = None
    findings: list[str] = Field(default_factory=list)
    missing_documents: list[str] = Field(default_factory=list)
    escalation_reason: str | None = None
    budget_exception_role_id: int | None = None


# Reads valid expense types and branches from the MCP tool server
async def read_options(client: ExpenseMCPClient) -> PolicyOptions:
    result = await client.call_tool("get_expense_policy_options")
    if not result.ok:
        raise PolicyUnavailable("Could not load expense types and branches from MCP.")
    return PolicyOptions.model_validate(result.data)


# Public wrapper called by GET /claims/policy-options in main.py
async def policy_options() -> PolicyOptions:
    try:
        async with ExpenseMCPClient() as client:
            return await read_options(client)
    except (OSError, TimeoutError, ValidationError, RuntimeError) as exc:
        raise PolicyUnavailable("Could not load expense types and branches from MCP.") from exc


# Main deterministic compliance check pipeline (plain Python rules, never decided by the LLM):
#   1) Ensure draft revision matches and amount check already passed
#   2) Fetch policy & remaining budget from MCP (get_expense_policy)
#   3) Enforce 45-day bill age rule & reject future dates + verify amount agreement
#   4) Enforce vendor confirmation if required by policy
#   5) Check for exact/near duplicates via MCP (check_duplicate)
#   6) Evaluate remaining budget (passes, or escalates for budget exception if exceeded)
async def check_policy(draft: DraftResponse, body: PolicyInput) -> PolicyReview:
    if draft.revision != body.revision:
        raise DraftConflict("The draft changed. Refresh and check policy again.")
    if draft.status != "ready_for_policy":
        return PolicyReview(status="pending", message="Resolve the amount check before checking policy.")

    try:
        async with ExpenseMCPClient() as client:
            options = await read_options(client)
            expense = next((item for item in options.expenses if item.id == body.expense_id), None)
            if expense is None or not any(item.id == body.branch_id for item in options.branches):
                return PolicyReview(status="pending", message="Select a current expense type and branch.")

            result = await client.call_tool("get_expense_policy", {
                "expense_type": expense.name,
                "branch_id": body.branch_id,
                "fiscal_year": fiscal_year_for(body.receipt_date.year, body.receipt_date.month),
                "month": body.receipt_date.month,
            })
            if not result.ok:
                raise PolicyUnavailable("The policy lookup failed.")
            policy = ExpensePolicyResult.model_validate(result.data)
    except (PolicyUnavailable, OSError, TimeoutError, ValidationError, RuntimeError):
        return PolicyReview(status="pending", message="Policy is unavailable. Try the check again later.")

    if not policy.found or policy.expense_id != body.expense_id:
        return PolicyReview(status="pending", message="No unique policy matched the selected expense type.")

    today_utc = datetime.now(timezone.utc).date()
    bill_age_days = (today_utc - body.receipt_date).days
    findings: list[str] = []
    date_invalid = bill_age_days < 0 or bill_age_days > 45
    if bill_age_days < 0:
        findings.append(
            f"Bill date {body.receipt_date.isoformat()} cannot be in the future (today is {today_utc.isoformat()})."
        )
    elif bill_age_days > 45:
        findings.append("Provide a bill dated within the last 45 days.")
    if draft.amount_check and draft.amount_check.receipt_paise is not None:
        findings.extend(amount_findings(draft.claimed_paise, draft.amount_check.receipt_paise))
    if findings:
        return PolicyReview(
            status="needs_correction",
            expense_name=expense.name,
            expense_group=policy.expense_category,
            vendor_required=policy.is_vendor_required,
            correction_field="receipt_date" if date_invalid else "amount",
            findings=findings,
            message=findings[0],
        )

    names = {page.vendor.value.strip().casefold() for page in draft.pages if page.vendor and page.vendor.value.strip()}
    if policy.is_vendor_required and not body.confirmed_vendor and len(names) != 1:
        return PolicyReview(
            status="needs_correction", vendor_required=True,
            correction_field="confirmed_vendor",
            expense_name=expense.name, expense_group=policy.expense_category,
            message="This expense type requires a vendor. Confirm the vendor from the receipt.",
        )

    duplicate = await review_duplicate(draft, body)
    budget = (
        review_budget(policy, draft.claimed_paise)
        if duplicate.status in {"clear", "possible_match"}
        else None
    )
    escalation_reason: str | None = None
    review_status: Literal["passed", "needs_correction", "pending", "escalated"] = "passed"
    summary_message = "The policy, 45-day, and vendor checks passed."

    if duplicate.status == "exact_match":
        review_status = "escalated"
        escalation_reason = "exact_duplicate"
        summary_message = duplicate.message
    elif duplicate.status == "possible_match":
        review_status = "escalated"
        escalation_reason = "near_duplicate"
        summary_message = duplicate.message
    elif duplicate.status in {"needs_reference", "unavailable"}:
        review_status = "pending"
        summary_message = duplicate.message
    elif budget and budget.status == "exception_required":
        review_status = "escalated"
        escalation_reason = "budget_exceeded"
        summary_message = budget.message

    pause_flow("policy_result")
    return PolicyReview(
        status=review_status,
        duplicate=duplicate,
        expense_name=expense.name,
        expense_group=policy.expense_category,
        budget=budget,
        vendor_required=policy.is_vendor_required,
        missing_documents=[],
        escalation_reason=escalation_reason,
        budget_exception_role_id=policy.budget_exception_role_id,
        message=summary_message,
    )

# Picks the bill/voucher reference number from user input first, else from unique extracted page reference
def receipt_reference(draft: DraftResponse, body: PolicyInput) -> str:
    references = {page.reference_number.value.strip() for page in draft.pages
                  if page.reference_number and page.reference_number.value.strip()}
    return body.bill_number or (references.pop() if len(references) == 1 else "")


# Calls MCP check_duplicate to detect active claims with matching branch + bill_date + bill_number/amount
async def review_duplicate(draft: DraftResponse, body: PolicyInput) -> DuplicateReview:
    number = receipt_reference(draft, body)
    if not number:
        return DuplicateReview(status="needs_reference", message=(
            "Confirm the bill or voucher number printed on the receipt to check for duplicates. "
            "If it has no number, the duplicate check remains pending."
        ))
    try:
        async with ExpenseMCPClient() as client:
            result = await client.call_tool("check_duplicate", {
                "branch_id": body.branch_id, "bill_date": body.receipt_date.isoformat(),
                "bill_number": number, "bill_amount": draft.claimed_paise / 100,
                "trace_id": str(draft.id),
            })
        if not result.ok:
            raise PolicyUnavailable("Duplicate lookup failed.")
        match = DuplicateCheckResult.model_validate(result.data)
    except (OSError, TimeoutError, ValidationError, RuntimeError):
        return DuplicateReview(status="unavailable", message="Duplicate lookup is unavailable. Retry the check.")
    if match.is_duplicate:
        return DuplicateReview(status="exact_match", message=(
            "Review required. An active claim has the same branch, bill number and bill date."
        ))
    if match.is_near_duplicate:
        return DuplicateReview(status="possible_match", message=(
            "Review required. Another active claim has the same branch, bill date and amount."
        ))
    return DuplicateReview(status="clear", message="No matching active claim was found.")
