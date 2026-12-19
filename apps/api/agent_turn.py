from __future__ import annotations
from collections.abc import AsyncIterator, Callable
from datetime import date, datetime, timezone
import logging
import re
from typing import Any
from apps.api.auth import AuthenticatedUser
from apps.api.policy_review import PolicyInput, PolicyReview, check_policy
from apps.api.agent.prompts import expense_instructions
from apps.api.agent.state import AgentTurnDecision, AgentTurnRequest, AgentTurnResult, ChatTurn, _derive_session_status, _compute_approver_brief
from apps.api.agent.tools import ClaimTools, _ALLOWED_TOOL_NAMES
from apps.api.claim_drafts import (
    DraftResponse, find_draft_for_receipt, get_draft, _create_initial_draft,
    _load_thread_state, _save_thread_state, _persist_draft_fields,
)
from apps.mcp.schemas import PolicyOption
from apps.worker.mcp_client import get_shared_mcp_pool
from packages.documents.triage import detect_prompt_injection
from packages.documents.voucher import PageReceipt
from packages.llm.gemini_receipts import VisionUnavailable
from packages.llm.tool_agent import run_tool_agent

logger = logging.getLogger(__name__)

def _user_profile_context(user: AuthenticatedUser) -> dict[str, Any]:
    return {
        "full_name": user.full_name,
        "user_name": user.user_name,
        "email": user.email,
        "role_name": user.role_name,
        "roles": user.roles,
        "employee_code": user.employee_code,
        "designation": user.designation,
        "staff_id": user.staff_id,
        "branch_scope": user.branch_scope,
        "default_branch_id": user.default_branch_id,
        "selected_branch_id": user.selected_branch_id,
        "branches": [b.model_dump() for b in user.branches],
    }


def _scan_prompt_injection(draft: DraftResponse | None, message: str) -> list[str]:
    flags = list(detect_prompt_injection(message))
    if draft is not None:
        for page in draft.pages:
            for val in (
                page.total.evidence if page.total else "",
                page.vendor.evidence if page.vendor else "",
                page.receipt_date.evidence if page.receipt_date else "",
                page.reference_number.evidence if page.reference_number else "",
                page.expense_description.evidence if page.expense_description else "",
                *(f"{f.label}: {f.value} ({f.evidence})" for f in page.additional_fields),
            ):
                if val:
                    flags.extend(detect_prompt_injection(val))
    return sorted(set(flags))


def extract_receipt_date(draft: DraftResponse) -> date | None:
    dates: set[date] = set()
    for page in draft.pages:
        if not page.receipt_date:
            continue
        raw = page.receipt_date.value.strip()
        candidates: set[date] = set()
        for fmt in (
            "%Y-%m-%d",
            "%d/%m/%Y",
            "%m/%d/%Y",
            "%d-%m-%Y",
            "%m-%d-%Y",
            "%d.%m.%Y",
            "%d %b %Y",
            "%d %B %Y",
        ):
            try:
                candidates.add(datetime.strptime(raw, fmt).date())
            except ValueError:
                continue
        if len(candidates) != 1:
            return None
        dates.update(candidates)
    return dates.pop() if len(dates) == 1 else None


def _fallback_reply(message: str, user: AuthenticatedUser) -> tuple[str, bool]:
    lowered = message.casefold().strip()
    branch_names = ", ".join(b.name for b in user.branches) if user.branches else "all active branches"

    if re.search(
        r"\b(who\s+(?:am\s+i|i\s+am)|my\s+(?:profile|role|branch|name|code|details|account)|which\s+branch|logged\s+in)\b",
        lowered,
    ):
        details = [
            f"You are signed in as {user.full_name} ({user.user_name})",
            f"role: {user.role_name}",
        ]
        if user.employee_code:
            details.append(f"employee code: {user.employee_code}")
        details.append(f"branch: {branch_names}")
        return ". ".join(details) + ".", False

    if re.fullmatch(r"(?:hi|hello|hey|good\s+(?:morning|afternoon|evening))[!?. ]*", lowered):
        return (
            f"Hello {user.full_name}! You can ask me about your profile, branch, or expense policy/budgets, "
            "or attach a receipt anytime to start an expense claim.",
            False,
        )

    return (
        "To start or verify an expense claim, please attach a receipt (PDF, PNG, or JPEG) using + Attach receipt.",
        True,
    )


async def stream_agent_turn(
    body: AgentTurnRequest,
    user: AuthenticatedUser,
    *,
    read_receipt_fn: Callable[[str], list[PageReceipt]] | None = None,
    mcp_pool: Any = None,
    policy_checker: Callable[[DraftResponse, PolicyInput], Any] = check_policy,
) -> AsyncIterator[dict[str, Any]]:
    """Run one unified LLM turn over deterministic draft/policy state and stream UI events."""
    pool = mcp_pool or get_shared_mcp_pool()
    draft: DraftResponse | None = None
    state: dict[str, Any] = {}
    thread_history: list[dict[str, Any]] = []

    if body.draft_id is not None:
        loaded = get_draft(body.draft_id)
        if loaded is None:
            yield {"type": "error", "status": 404, "message": "Claim draft not found."}
            return
        if loaded.user_id is not None and loaded.user_id != user.user_id and user.role_name != "super_admin":
            yield {"type": "error", "status": 403, "message": "You do not have access to this claim draft."}
            return
        if body.revision is not None and loaded.revision != body.revision:
            yield {"type": "error", "status": 409, "message": "The draft changed. Reload and try again."}
            return
        draft = loaded
        state, thread_history = _load_thread_state(draft.id, draft.revision)
    elif body.receipt_id is not None:
        existing = find_draft_for_receipt(body.receipt_id)
        if existing is not None:
            if existing.user_id is not None and existing.user_id != user.user_id and user.role_name != "super_admin":
                yield {"type": "error", "status": 403, "message": "You do not have access to this claim draft."}
                return
            draft = existing
            state, thread_history = _load_thread_state(draft.id, draft.revision)
        else:
            if read_receipt_fn is None:
                from apps.api.main import read_saved_receipt

                read_receipt_fn = read_saved_receipt
            yield {"type": "thought", "message": "Reading receipt fields and evidence…"}
            pages = read_receipt_fn(body.receipt_id.hex)
            draft = _create_initial_draft(receipt_id=body.receipt_id, pages=pages, user=user)
            detected_date = extract_receipt_date(draft)
            state = {
                "branch_id": user.effective_branch_id(),
                "receipt_date": detected_date.isoformat() if detected_date else None,
            }
            _save_thread_state(draft.id, draft.revision, state)

    if draft is not None:
        default_branch = user.effective_branch_id(state.get("branch_id") or draft.branch_id)
        if default_branch is not None and not state.get("branch_id"):
            state["branch_id"] = default_branch

    injection_flags = _scan_prompt_injection(draft, body.message)
    if injection_flags:
        reason = f"Prompt injection suspected: {', '.join(injection_flags)}"
        yield {"type": "reflection", "message": reason}
        result = AgentTurnResult(
            session_status="escalated",
            reply=f"I paused this request for human review because suspicious instructions were detected ({', '.join(injection_flags)}).",
            draft=draft,
            inputs=state,
            escalation_reason="prompt_injection_suspected",
            approver_brief=f"Escalated automatically: {reason}. Human review required.",
        )
        yield {"type": "result", "turn": result.model_dump(mode="json")}
        return

    tools = ClaimTools(draft, state, user, pool, policy_checker, _persist_draft_fields, _save_thread_state)

    async def on_event(event: dict[str, Any]) -> None:
        tools.collected_events.append(event)

    today = datetime.now(timezone.utc).date()
    history_payload = [
        *[m.model_dump() for m in (draft.messages if draft else [])],
        *thread_history[-8:],
        *[t.model_dump() for t in body.history[-8:]],
    ]

    instruction = expense_instructions(today)

    context_payload: dict[str, Any] = {
        "today": today.isoformat(),
        "user_profile": _user_profile_context(user),
        "has_draft": draft is not None,
        "current_message": body.message,
    }
    if draft is not None:
        context_payload["draft"] = draft.model_dump(mode="json")
        context_payload["policy_state"] = {k: v for k, v in state.items() if k != "latest_policy_review"}
        if tools.latest_review is not None:
            context_payload["latest_policy_review"] = tools.latest_review.model_dump(mode="json")
    if history_payload:
        context_payload["history"] = history_payload[-8:]

    traces: list[dict[str, Any]] = []
    decision: AgentTurnDecision
    try:
        tool_definitions = await tools.definitions()
        outcome = await run_tool_agent(
            instruction=instruction,
            context=context_payload,
            tools=tool_definitions,
            allowed_tools={tool["name"] for tool in tool_definitions},
            executor=tools.execute,
            output_schema=AgentTurnDecision,
            max_steps=8,
            on_event=on_event,
        )
        for ev in tools.collected_events:
            yield ev
        traces = [t.model_dump(mode="json") for t in outcome.traces]
        decision = outcome.output
    except (VisionUnavailable, OSError, TimeoutError, RuntimeError) as exc:
        logger.warning("Unified agent turn failed (%s: %s)", type(exc).__name__, exc)
        for ev in tools.collected_events:
            yield ev
        if tools.draft is None:
            fb_reply, fb_needs_receipt = _fallback_reply(body.message, user)
            result = AgentTurnResult(
                session_status="chatting",
                reply=fb_reply,
                needs_receipt=fb_needs_receipt,
                tool_traces=traces,
            )
            yield {"type": "result", "turn": result.model_dump(mode="json")}
            return
        decision = AgentTurnDecision(
            reply=(
                tools.latest_review.message
                if tools.latest_review
                else "I couldn't reach the AI service right now. Check the draft details and try sending your message again."
            )
        )

    draft = tools.draft
    latest_review = tools.latest_review

    if draft is not None:
        _save_thread_state(
            draft.id,
            draft.revision,
            state,
            employee_message=body.message,
            assistant_reply=decision.reply,
        )
        refreshed = get_draft(draft.id)
        if refreshed is not None:
            draft = refreshed

    quick_options: list[PolicyOption] = []
    if decision.ask_field in ("expense_id", "branch_id"):
        try:
            opts = await tools.load_scoped_options()
            quick_options = opts.expenses if decision.ask_field == "expense_id" else opts.branches
        except Exception:
            quick_options = []

    session_status = _derive_session_status(draft, state, latest_review)
    needs_receipt = (draft is None) and ("receipt" in decision.reply.lower() or "attach" in decision.reply.lower())
    approver_brief = _compute_approver_brief(session_status, draft, latest_review, state.get("receipt_date"))

    result = AgentTurnResult(
        session_status=session_status,
        reply=decision.reply,
        ask_field=decision.ask_field,
        quick_options=quick_options,
        draft=draft,
        inputs={k: v for k, v in state.items() if k != "latest_policy_review"},
        policy_review=latest_review,
        escalation_reason=latest_review.escalation_reason if latest_review else None,
        approver_brief=approver_brief,
        needs_receipt=needs_receipt,
        tool_traces=traces,
    )
    yield {"type": "result", "turn": result.model_dump(mode="json")}
