"""Typed durable state and dynamic plan models for apps/worker."""
from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from apps.api.policy_review import PolicyReview
from packages.documents.reflection import ReflectionResult

StepStatus = Literal["pending", "active", "done", "attention", "error", "skipped"]


class AgentPlanStep(BaseModel):
    """Single dynamically generated step in the claim agent's execution plan."""

    id: str
    label: str
    status: StepStatus = "pending"


class AgentRunResult(BaseModel):
    """Final outcome of a single bounded agent execution run."""

    run_id: UUID
    draft_id: UUID
    revision: int
    status: Literal[
        "needs_employee_input",
        "ready_for_confirmation",
        "escalated_human_review",
        "failed",
    ]
    plan: list[AgentPlanStep] = Field(default_factory=list)
    resolved_inputs: dict[str, Any] = Field(default_factory=dict)
    policy_review: PolicyReview | None = None
    reflection: ReflectionResult | None = None
    missing_fields: list[str] = Field(default_factory=list)
    next_question: str | None = None
    escalation_reason: str | None = None
    approver_brief: str | None = None
    tool_traces: list[dict[str, Any]] = Field(default_factory=list)
