from __future__ import annotations
from typing import Any, Literal
from uuid import UUID
from pydantic import BaseModel, Field
from apps.api.claim_drafts import DraftResponse
from apps.api.policy_review import PolicyReview
from apps.mcp.schemas import PolicyOption

SessionStatus = Literal[
    "chatting",
    "collecting",
    "awaiting_confirmation",
    "awaiting_creation",
    "escalated",
    "completed",
    "rejected",
]

AskField = Literal[
    "expense_id",
    "branch_id",
    "receipt_date",
    "confirmed_vendor",
    "bill_number",
    "claimed_inr",
    "line_item",
]

class ChatTurn(BaseModel):
    role: Literal["employee", "assistant"]
    content: str = Field(..., min_length=1, max_length=1500)


class AgentTurnRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=1500)
    draft_id: UUID | None = None
    receipt_id: UUID | None = None
    revision: int | None = None
    history: list[ChatTurn] = Field(default_factory=list, max_length=12)


class AgentTurnDecision(BaseModel):
    reply: str
    ask_field: AskField | None = None


class AgentTurnResult(BaseModel):
    session_status: SessionStatus
    reply: str
    ask_field: AskField | None = None
    quick_options: list[PolicyOption] = Field(default_factory=list)
    draft: DraftResponse | None = None
    inputs: dict[str, Any] = Field(default_factory=dict)
    policy_review: PolicyReview | None = None
    escalation_reason: str | None = None
    approver_brief: str | None = None
    needs_receipt: bool = False
    tool_traces: list[dict[str, Any]] = Field(default_factory=list)


def _derive_session_status(
    draft: DraftResponse | None,
    state: dict[str, Any],
    policy_review: PolicyReview | None,
) -> SessionStatus:
    if draft is None:
        return "chatting"
    if state.get("rejected_stage") or state.get("exception_decision") == "reject":
        return "rejected"
    if state.get("creation", {}).get("claim_id"):
        return "completed"
    if state.get("review_confirmed") or (
        draft.messages and draft.messages[-1].content.startswith("Draft review confirmed for INR ")
    ):
        return "awaiting_creation"
    if policy_review and policy_review.status in ("passed", "escalated"):
        return "awaiting_confirmation"
    return "collecting"


def _compute_approver_brief(
    status: SessionStatus,
    draft: DraftResponse | None,
    policy_review: PolicyReview | None,
    receipt_dt: str | None,
) -> str | None:
    if status != "awaiting_confirmation" or draft is None or policy_review is None:
        return None
    amount_inr = (draft.claimed_paise or 0) / 100
    exp_name = policy_review.expense_name or "Expense"
    dt_label = receipt_dt or "unknown date"
    if policy_review.status == "escalated":
        return (
            f"Escalation required: {policy_review.message} "
            f"(Draft INR {amount_inr:,.2f} for {exp_name} dated {dt_label})."
        )
    return (
        f"Draft ready for confirmation: INR {amount_inr:,.2f} for {exp_name} dated {dt_label}. "
        f"{policy_review.message}"
    )
