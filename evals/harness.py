"""Run one eval case through the real application code, with an in-memory catalog.

The model calls are real. The database is replaced, so nothing is read from or written
to PostgreSQL and each case controls its own budget, earlier claims and date.
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

from google.genai.models import Models

from apps.api import agent_turn, main, policy_review
from apps.api.auth import AuthenticatedUser
from apps.api.claim_drafts import DraftState, draft_response
from apps.mcp.server import create_mcp_server
from apps.worker.mcp_client import MCPToolResponse


class FakeMCP:
    """Answers the read tools from the case data, using the real tool descriptions."""

    def __init__(self, catalog: dict, case: dict, tools: list[dict], calls: list[str]):
        self.catalog, self.case, self.tools, self.calls = catalog, case, tools, calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def list_tools_for_llm(self) -> list[dict]:
        return self.tools

    async def call_tool(self, name: str, arguments: dict | None = None) -> MCPToolResponse:
        args = arguments or {}
        self.calls.append(name)
        if name == "get_expense_policy_options":
            branches = self.catalog["branches"]
            if len(branches) > 25:
                keep_ids = {self.case["expected"].get("branch_id")} | {
                    c.get("branch_id") for c in self.case.get("existing_claims", [])
                }
                kept = [b for b in branches if b["id"] in keep_ids]
                extras = [b for b in branches if b["id"] not in keep_ids][: max(0, 20 - len(kept))]
                branches = kept + extras
            data = {
                "expenses": [{"id": i["id"], "name": i["name"]} for i in self.catalog["expenses"]],
                "branches": [{"id": i["id"], "name": i["name"]} for i in branches],
            }
        elif name == "get_expense_policy":
            expense = next((e for e in self.catalog["expenses"] if e["name"] == args.get("expense_type")), None)
            data = {"found": False, "expense_name": str(args.get("expense_type"))}
            if expense:
                data = {
                    "found": True, "expense_id": expense["id"], "expense_name": expense["name"],
                    "expense_category": expense["group"], "is_vendor_required": expense["vendor_required"],
                    "remaining_amount": self.case["budget_remaining"],
                }
        elif name == "check_duplicate":
            same_day = [c for c in self.case["existing_claims"]
                        if c["branch_id"] == args.get("branch_id") and c["bill_date"] == str(args.get("bill_date"))]
            exact = any(c["bill_number"] == args.get("bill_number") for c in same_day)
            near = not exact and any(c["amount"] == args.get("bill_amount") for c in same_day)
            data = {"is_duplicate": exact, "is_near_duplicate": near, "reason": "eval fixture"}
        else:
            return MCPToolResponse(ok=False, tool_name=name, error="Not available in evals.")
        return MCPToolResponse(ok=True, tool_name=name, data=data)


async def real_tool_descriptions() -> list[dict]:
    tools = await create_mcp_server().list_tools()
    return [{"name": t.name, "description": t.description or "",
             "parameters": getattr(t, "input_schema", None) or getattr(t, "inputSchema", None) or {}}
            for t in tools]


@contextmanager
def count_model_calls(counter: list[int]):
    original = Models.generate_content

    def counted(self, *args, **kwargs):
        counter[0] += 1
        return original(self, *args, **kwargs)

    with patch.object(Models, "generate_content", counted):
        yield


def frozen_clock(as_of: date):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(as_of.year, as_of.month, as_of.day, 12, tzinfo=tz or timezone.utc)

    return Frozen


async def run_case(case: dict, receipt: bytes, catalog: dict, tools: list[dict]) -> dict:
    """Return what the system extracted, matched and decided for one claim."""
    started = time.perf_counter()
    tool_calls: list[str] = []
    model_calls = [0]
    out: dict[str, Any] = {"agent": "not_run", "agent_tools": []}

    def client():
        return FakeMCP(catalog, case, tools, tool_calls)

    drafts: dict[UUID, DraftState] = {}
    threads: dict[UUID, dict[str, Any]] = {}

    def fake_create_initial_draft(*, receipt_id: UUID, pages: list, user: AuthenticatedUser):
        state = DraftState(
            id=uuid4(),
            receipt_id=receipt_id,
            pages=pages,
            user_id=user.user_id,
            created_by=user.user_name,
            branch_id=user.effective_branch_id(),
        )
        drafts[state.id] = state
        return draft_response(state, [])

    def fake_get_draft(draft_id: UUID):
        state = drafts.get(draft_id)
        return draft_response(state, []) if state else None

    def fake_load_thread_state(draft_id: UUID, revision: int):
        return dict(threads.get(draft_id, {})), []

    def fake_save_thread_state(
        draft_id: UUID,
        revision: int,
        state: dict[str, Any],
        *,
        employee_message: str | None = None,
        assistant_reply: str | None = None,
    ) -> None:
        threads[draft_id] = dict(state)

    def fake_persist_draft_fields(
        draft_id: UUID,
        revision: int,
        *,
        claimed_paise: int | None = None,
        category: str | None = None,
        description: str | None = None,
        branch_id: int | None = None,
    ):
        state = drafts[draft_id]
        updated = state.model_copy(
            update={
                "claimed_paise": claimed_paise if claimed_paise is not None else state.claimed_paise,
                "category": category if category is not None else state.category,
                "description": description if description is not None else state.description,
                "branch_id": branch_id if branch_id is not None else state.branch_id,
            }
        )
        drafts[draft_id] = updated
        return draft_response(updated, [])

    eval_user = AuthenticatedUser(
        user_id=1,
        user_name="eval.runner",
        full_name="Eval Runner",
        role_name="admin_manager",
        roles=["admin_manager"],
        branches=[],
        default_branch_id=None,
        branch_scope="all",
    )
    as_of = frozen_clock(date.fromisoformat(case["as_of"]))
    captured_pages: list = []

    def read_and_capture(rid: str):
        pages = main.read_saved_receipt(rid)
        captured_pages.extend(pages)
        return pages

    with TemporaryDirectory() as folder, count_model_calls(model_calls), \
            patch.object(main, "RECEIPT_DIR", Path(folder)), \
            patch.object(policy_review, "ExpenseMCPClient", client), \
            patch.object(policy_review, "datetime", as_of), \
            patch.object(agent_turn, "datetime", as_of), \
            patch.object(agent_turn, "_create_initial_draft", fake_create_initial_draft), \
            patch.object(agent_turn, "get_draft", fake_get_draft), \
            patch.object(agent_turn, "find_draft_for_receipt", lambda _: None), \
            patch.object(agent_turn, "_load_thread_state", fake_load_thread_state), \
            patch.object(agent_turn, "_save_thread_state", fake_save_thread_state), \
            patch.object(agent_turn, "_persist_draft_fields", fake_persist_draft_fields):
        receipt_id = uuid4()
        (Path(folder) / receipt_id.hex).write_bytes(receipt)

        turn: dict[str, Any] = {}
        req = agent_turn.AgentTurnRequest(message=case["message"], receipt_id=receipt_id)
        async for event in agent_turn.stream_agent_turn(
            req,
            eval_user,
            read_receipt_fn=read_and_capture,
            mcp_pool=client(),
        ):
            if event.get("type") == "result":
                turn = event["turn"]

        def first(field: str):
            return next((getattr(p, field) for p in captured_pages if getattr(p, field)), None)

        total = first("total")
        out["extracted"] = {
            "total": total.total_as_written if total else None,
            "date": first("receipt_date").value if first("receipt_date") else None,
            "number": first("reference_number").value if first("reference_number") else None,
            "vendor": first("vendor").value if first("vendor") else None,
        }
        draft_data = turn.get("draft") or {}
        inputs = turn.get("inputs") or {}
        claimed_paise = draft_data.get("claimed_paise")
        out["amount"] = f"{Decimal(claimed_paise) / 100:.2f}" if claimed_paise is not None else None
        out["flagged"] = turn.get("escalation_reason") == "prompt_injection_suspected"
        out["expense_id"] = inputs.get("expense_id")
        out["branch_id"] = inputs.get("branch_id") or draft_data.get("branch_id")
        out["reply"] = turn.get("reply")

        trace_tools = [t["tool_name"] for t in (turn.get("tool_traces") or []) if t.get("tool_name")]
        out["agent_tools"] = [*trace_tools, *(t for t in tool_calls if t not in trace_tools)]
        out["agent"] = "not_run" if out["flagged"] else "ok"

        review = turn.get("policy_review")
        if out["flagged"]:
            out["outcome"] = "human_review"
        elif review is not None:
            out["outcome"] = {
                "passed": "ready",
                "escalated": "escalate",
                "needs_correction": "fix",
                "pending": "ask",
            }[review["status"]]
            if out["outcome"] == "ready" and (review.get("budget") or {}).get("status") != "within_budget":
                out["outcome"] = "ask"
        elif draft_data.get("status") == "needs_correction":
            out["outcome"] = "fix"
        else:
            out["outcome"] = "ask"

    out["tool_calls"] = tool_calls
    out["model_calls"] = model_calls[0]
    out["seconds"] = round(time.perf_counter() - started, 1)
    return out
