"""Bounded Agentic Orchestrator for Expense Claim triage, reflection, MCP investigation, and gating."""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from datetime import date
import hashlib
import json
import logging
import time
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field

from apps.api.claim_drafts import DraftResponse
from apps.api.policy_resolution import receipt_date, resolve_inputs
from apps.api.policy_review import PolicyInput, PolicyReview, check_policy
from apps.mcp.schemas import PolicyOptions
from apps.worker.mcp_client import ExpenseMCPClient
from apps.worker.state import AgentPlanStep, AgentRunResult
from packages.documents.reflection import ReflectionResult, verify_page_grounding
from packages.documents.triage import detect_prompt_injection
from packages.llm.gemini_receipts import VisionUnavailable
from packages.llm.tool_agent import ToolCallTrace, run_tool_agent

MAX_TOOL_CALLS_PER_STEP = 8
READ_ONLY_INVESTIGATION_TOOLS = frozenset(
    {
        "get_expense_policy_options",
        "get_expense_policy",
        "check_duplicate",
        "get_claim_details",
    }
)


class InvestigationSummary(BaseModel):
    """Structured output returned by the bounded MCP investigation sub-agent."""

    expense_id: int | None = None
    branch_id: int | None = None
    receipt_date: date | None = None
    bill_number: str | None = None
    confirmed_vendor: str | None = None
    investigation_notes: str = ""
    recommended_question: str | None = None
    missing_fields: list[str] = Field(default_factory=list)
    approver_brief: str = ""


def _chain_hash(prev_hash: str, payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(prev_hash.encode("utf-8") + b"|" + encoded).hexdigest()


def build_dynamic_plan(draft: DraftResponse, *, has_unreadable: bool, has_injection: bool) -> list[AgentPlanStep]:
    """Generate a claim-specific dynamic plan instead of a static fixed pipeline."""
    if has_injection:
        return [
            AgentPlanStep(id="triage", label="Inspect receipt & detect adversarial instructions", status="attention"),
            AgentPlanStep(id="escalate", label="Escalate suspicious claim to human review", status="active"),
        ]
    if has_unreadable:
        return [
            AgentPlanStep(id="triage", label="Inspect receipt readability", status="attention"),
            AgentPlanStep(id="clarify", label="Request clearer receipt upload from employee", status="active"),
        ]
    if draft.status != "ready_for_policy":
        return [
            AgentPlanStep(id="extract", label="Extract receipt fields & verify against evidence", status="done"),
            AgentPlanStep(id="reconcile", label="Reconcile claimed amount with receipt total", status="attention"),
            AgentPlanStep(id="clarify", label="Ask employee to confirm or fix amount", status="active"),
        ]

    steps = [
        AgentPlanStep(id="verify_ocr", label="Verify extracted fields & scan for prompt injection", status="active"),
        AgentPlanStep(id="investigate_mcp", label="Investigate policy, catalog & duplicates via MCP tools", status="pending"),
        AgentPlanStep(id="rule_gate", label="Run deterministic 45-day, vendor & budget gate", status="pending"),
    ]
    if draft.claimed_paise and draft.claimed_paise >= 500_000:
        steps.append(AgentPlanStep(id="brief", label="Generate evidence-linked approver risk brief", status="pending"))
    else:
        steps.append(AgentPlanStep(id="brief", label="Prepare confirmation & approver summary", status="pending"))
    return steps


def _update_step(plan: list[AgentPlanStep], step_id: str, status: str) -> list[dict[str, str]]:
    for step in plan:
        if step.id == step_id:
            step.status = status  # type: ignore[assignment]
    return [step.model_dump() for step in plan]


def _inspect_draft_grounding(draft: DraftResponse) -> ReflectionResult:
    combined_notes: list[str] = []
    injection_flags: list[str] = []
    ambiguous: list[str] = []
    for page in draft.pages:
        page_text = " ".join(
            filter(
                None,
                [
                    page.total.evidence if page.total else "",
                    page.vendor.evidence if page.vendor else "",
                    page.receipt_date.evidence if page.receipt_date else "",
                    page.reference_number.evidence if page.reference_number else "",
                    page.expense_description.evidence if page.expense_description else "",
                    *(f"{f.label}: {f.value} ({f.evidence})" for f in page.additional_fields),
                ],
            )
        )
        res = verify_page_grounding(page, page_text)
        combined_notes.extend(res.notes)
        injection_flags.extend(res.injection_flags)
        ambiguous.extend(res.ambiguous_fields)
    for msg in draft.messages:
        if msg.role == "employee":
            injection_flags.extend(detect_prompt_injection(msg.content))
    unique_flags = sorted(set(injection_flags))
    return ReflectionResult(
        grounded=True,
        ambiguous_fields=sorted(set(ambiguous)),
        injection_flags=unique_flags,
        needs_human_clarification=bool(ambiguous or unique_flags),
        notes=combined_notes,
    )


def _persist_checkpoint(
    *,
    run_id: UUID,
    draft_id: UUID,
    node_name: str,
    status: str,
    plan: list[AgentPlanStep],
    state: dict[str, Any],
    step_index: int,
    traces: list[dict[str, Any]],
    duration_ms: float,
    prev_hash: str,
) -> str:
    """Persist run and chained audit step to Postgres if configured; fail-safe in offline tests."""
    next_hash = _chain_hash(
        prev_hash,
        {"run_id": str(run_id), "step": step_index, "node": node_name, "status": status, "traces": traces},
    )
    try:
        from psycopg.types.json import Jsonb
        from apps.api.database import connect

        with connect() as db:
            db.execute(
                """
                INSERT INTO expense_agent_runs (run_id, draft_id, current_node, status, plan, state, step_budget_remaining)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (run_id) DO UPDATE SET
                    current_node = EXCLUDED.current_node,
                    status = EXCLUDED.status,
                    plan = EXCLUDED.plan,
                    state = EXCLUDED.state,
                    step_budget_remaining = EXCLUDED.step_budget_remaining,
                    updated_at = now()
                """,
                (
                    run_id,
                    draft_id,
                    node_name,
                    status,
                    Jsonb([p.model_dump() for p in plan]),
                    Jsonb(state),
                    max(0, MAX_TOOL_CALLS_PER_STEP - len(traces)),
                ),
            )
            db.execute(
                """
                INSERT INTO expense_agent_steps
                    (run_id, step_index, node_name, tool_calls, duration_ms, outcome, prev_hash, entry_hash)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (run_id, step_index) DO NOTHING
                """,
                (run_id, step_index, node_name, Jsonb(traces), duration_ms, status, prev_hash, next_hash),
            )
    except Exception as exc:
        logging.getLogger(__name__).debug("Agent checkpoint skipped (DB unavailable or unmigrated): %s", exc)
    return next_hash


class ExpenseClaimAgentRunner:
    """Coordinates dynamic planning, OCR reflection, bounded MCP tool loops, and rule gates."""

    def __init__(
        self,
        *,
        mcp_client_factory: Callable[[], ExpenseMCPClient] = ExpenseMCPClient,
        policy_checker: Callable[[DraftResponse, PolicyInput], Any] = check_policy,
        persist_checkpoints: bool = True,
    ) -> None:
        self._mcp_client_factory = mcp_client_factory
        self._policy_checker = policy_checker
        self._persist_checkpoints = persist_checkpoints

    async def stream_run(
        self,
        draft: DraftResponse,
        *,
        existing_inputs: dict[str, Any] | None = None,
        use_tool_loop: bool = True,
    ) -> AsyncIterator[dict[str, Any]]:
        """Execute a bounded agentic run and yield structured UI/audit events."""
        run_id = uuid4()
        t0 = time.perf_counter()
        prev_hash = "0" * 64
        existing_inputs = dict(existing_inputs or {})

        has_unreadable = not any(page.source != "unreadable" for page in draft.pages)
        reflection = _inspect_draft_grounding(draft)
        has_injection = bool(reflection.injection_flags)

        plan = build_dynamic_plan(draft, has_unreadable=has_unreadable, has_injection=has_injection)
        yield {"type": "plan", "title": "Dynamic agent plan", "steps": [s.model_dump() for s in plan]}

        if has_injection:
            reason = f"Prompt injection suspected: {', '.join(reflection.injection_flags)}"
            yield {"type": "reflection", "message": reason}
            if self._persist_checkpoints:
                _persist_checkpoint(
                    run_id=run_id, draft_id=draft.id, node_name="triage_injection",
                    status="waiting_human_review", plan=plan, state={"escalation_reason": reason},
                    step_index=0, traces=[], duration_ms=(time.perf_counter() - t0) * 1000, prev_hash=prev_hash,
                )
            result = AgentRunResult(
                run_id=run_id,
                draft_id=draft.id,
                revision=draft.revision,
                status="escalated_human_review",
                plan=plan,
                reflection=reflection,
                escalation_reason="prompt_injection_suspected",
                approver_brief=f"Escalated automatically: {reason}. Human review required before proceeding.",
            )
            yield {"type": "result", "agent_run": result.model_dump(mode="json")}
            return

        if has_unreadable or draft.status != "ready_for_policy":
            result = AgentRunResult(
                run_id=run_id,
                draft_id=draft.id,
                revision=draft.revision,
                status="needs_employee_input",
                plan=plan,
                reflection=reflection,
                next_question=draft.messages[-1].content if draft.messages else "Please clarify your claim details.",
            )
            yield {"type": "result", "agent_run": result.model_dump(mode="json")}
            return

        # Step 1 complete: OCR / injection verification
        yield {"type": "reflection", "message": "Receipt evidence verified; no adversarial instructions found."}
        yield {"type": "plan", "title": "Dynamic agent plan", "steps": _update_step(plan, "verify_ocr", "done")}
        yield {"type": "plan", "title": "Dynamic agent plan", "steps": _update_step(plan, "investigate_mcp", "active")}

        collected_events: list[dict[str, Any]] = []
        traces: list[dict[str, Any]] = []
        resolved: dict[str, Any] = {
            "expense_id": existing_inputs.get("expense_id"),
            "branch_id": existing_inputs.get("branch_id"),
            "receipt_date": existing_inputs.get("receipt_date") or (receipt_date(draft).isoformat() if receipt_date(draft) else None),
            "bill_number": existing_inputs.get("bill_number") or "",
            "confirmed_vendor": existing_inputs.get("confirmed_vendor") or "",
        }
        approver_brief = ""

        async with self._mcp_client_factory() as client:
            tools = await client.list_tools_for_llm()
            if use_tool_loop:
                async def executor(name: str, args: dict[str, Any]) -> dict[str, Any]:
                    resp = await client.call_tool(name, args)
                    return resp.model_dump(mode="json")

                async def capture_event(ev: dict[str, Any]) -> None:
                    collected_events.append(ev)

                instruction = (
                    "You are the Expense Compliance Investigation Agent. "
                    "Use only the read-only MCP tools provided to: "
                    "(1) load expense & branch catalog via get_expense_policy_options and match expense_id/branch_id strictly from evidence, "
                    "(2) check duplicates via check_duplicate (and if is_near_duplicate is true, call get_claim_details on the match to explain why), "
                    "(3) check branch policy & budget via get_expense_policy. "
                    "Never invent values. If a required field is missing, list it in missing_fields and write a concise recommended_question."
                )
                try:
                    outcome = await run_tool_agent(
                        instruction=instruction,
                        context={
                            "draft_id": str(draft.id),
                            "claimed_inr": (draft.claimed_paise or 0) / 100,
                            "category": draft.category,
                            "description": draft.description,
                            "existing_inputs": resolved,
                            "messages": [m.model_dump() for m in draft.messages[-6:]],
                            "pages": [p.model_dump(mode="json") for p in draft.pages],
                        },
                        tools=tools,
                        allowed_tools=set(READ_ONLY_INVESTIGATION_TOOLS),
                        executor=executor,
                        output_schema=InvestigationSummary,
                        max_steps=MAX_TOOL_CALLS_PER_STEP,
                        on_event=capture_event,
                    )
                    for ev in collected_events:
                        yield ev
                    traces = [t.model_dump(mode="json") for t in outcome.traces]
                    inv: InvestigationSummary = outcome.output
                    resolved["expense_id"] = resolved["expense_id"] or inv.expense_id
                    resolved["branch_id"] = resolved["branch_id"] or inv.branch_id
                    if not resolved["receipt_date"] and inv.receipt_date:
                        resolved["receipt_date"] = inv.receipt_date.isoformat()
                    if not resolved["bill_number"] and inv.bill_number:
                        resolved["bill_number"] = inv.bill_number
                    if not resolved["confirmed_vendor"] and inv.confirmed_vendor:
                        resolved["confirmed_vendor"] = inv.confirmed_vendor
                    approver_brief = inv.approver_brief
                except VisionUnavailable as exc:
                    yield {"type": "thought", "message": f"Tool agent fallback to deterministic resolver ({exc})"}
                    opt_res = await client.call_tool("get_expense_policy_options")
                    if opt_res.ok:
                        options = PolicyOptions.model_validate(opt_res.data)
                        fallback = resolve_inputs(draft, options)
                        for k in ("expense_id", "branch_id"):
                            resolved[k] = resolved[k] or fallback.get(k)
                        if not resolved["receipt_date"] and fallback.get("receipt_date"):
                            resolved["receipt_date"] = fallback["receipt_date"].isoformat()
            else:
                opt_res = await client.call_tool("get_expense_policy_options")
                if opt_res.ok:
                    options = PolicyOptions.model_validate(opt_res.data)
                    fallback = resolve_inputs(draft, options)
                    for k in ("expense_id", "branch_id"):
                        resolved[k] = resolved[k] or fallback.get(k)
                    if not resolved["receipt_date"] and fallback.get("receipt_date"):
                        resolved["receipt_date"] = fallback["receipt_date"].isoformat()

        if self._persist_checkpoints:
            prev_hash = _persist_checkpoint(
                run_id=run_id, draft_id=draft.id, node_name="investigate_mcp",
                status="running", plan=plan, state={"resolved": resolved},
                step_index=1, traces=traces, duration_ms=(time.perf_counter() - t0) * 1000, prev_hash=prev_hash,
            )

        missing = [k for k in ("expense_id", "branch_id", "receipt_date") if not resolved.get(k)]
        if missing:
            yield {"type": "plan", "title": "Dynamic agent plan", "steps": _update_step(plan, "investigate_mcp", "attention")}
            result = AgentRunResult(
                run_id=run_id,
                draft_id=draft.id,
                revision=draft.revision,
                status="needs_employee_input",
                plan=plan,
                resolved_inputs=resolved,
                reflection=reflection,
                missing_fields=missing,
                next_question=f"Please provide {', '.join(missing)} to complete policy checks.",
                tool_traces=traces,
            )
            yield {"type": "result", "agent_run": result.model_dump(mode="json")}
            return

        yield {"type": "plan", "title": "Dynamic agent plan", "steps": _update_step(plan, "investigate_mcp", "done")}
        yield {"type": "plan", "title": "Dynamic agent plan", "steps": _update_step(plan, "rule_gate", "active")}

        policy_input = PolicyInput(
            revision=draft.revision,
            expense_id=int(resolved["expense_id"]),
            branch_id=int(resolved["branch_id"]),
            receipt_date=date.fromisoformat(str(resolved["receipt_date"])),
            bill_number=str(resolved.get("bill_number") or ""),
            confirmed_vendor=str(resolved.get("confirmed_vendor") or ""),
        )
        policy_review: PolicyReview = await self._policy_checker(draft, policy_input)
        yield {"type": "check", "policy_review": policy_review.model_dump(mode="json")}

        gate_state = "done" if policy_review.status == "passed" else "attention"
        yield {"type": "plan", "title": "Dynamic agent plan", "steps": _update_step(plan, "rule_gate", gate_state)}
        yield {"type": "plan", "title": "Dynamic agent plan", "steps": _update_step(plan, "brief", "done")}

        if policy_review.status == "needs_correction":
            final_status = "needs_employee_input"
        elif policy_review.status == "escalated":
            final_status = "escalated_human_review"
        else:
            final_status = "ready_for_confirmation"

        if not approver_brief:
            approver_brief = (
                f"Claimed INR {(draft.claimed_paise or 0) / 100:,.2f} for {policy_review.expense_name or 'Expense'} "
                f"dated {policy_input.receipt_date.isoformat()}. {policy_review.message}"
            )

        if self._persist_checkpoints:
            _persist_checkpoint(
                run_id=run_id, draft_id=draft.id, node_name="rule_gate",
                status="waiting_human_review" if final_status == "escalated_human_review" else "ready_for_approval",
                plan=plan, state={"resolved": resolved, "policy": policy_review.model_dump(mode="json")},
                step_index=2, traces=traces, duration_ms=(time.perf_counter() - t0) * 1000, prev_hash=prev_hash,
            )

        result = AgentRunResult(
            run_id=run_id,
            draft_id=draft.id,
            revision=draft.revision,
            status=final_status,
            plan=plan,
            resolved_inputs=resolved,
            policy_review=policy_review,
            reflection=reflection,
            escalation_reason=policy_review.escalation_reason,
            approver_brief=approver_brief,
            tool_traces=traces,
        )
        yield {"type": "result", "agent_run": result.model_dump(mode="json")}
