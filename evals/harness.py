"""Run one eval case through the real application code, with an in-memory catalog.

The model calls are real. The database is replaced, so nothing is read from or written
to PostgreSQL and each case controls its own budget, earlier claims and date.
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from google.genai.models import Models

from apps.api import main, policy_review
from apps.api.claim_drafts import DraftMessage, DraftState, draft_response
from apps.mcp.server import create_mcp_server
from apps.worker import agent_runner
from apps.worker.mcp_client import MCPToolResponse
from packages.llm.claim_messages import interpret_claim_message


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
            data = {key: [{"id": i["id"], "name": i["name"]} for i in self.catalog[key]]
                    for key in ("expenses", "branches")}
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
    out: dict = {"agent": "not_run", "agent_tools": []}

    def client():
        return FakeMCP(catalog, case, tools, tool_calls)

    with TemporaryDirectory() as folder, count_model_calls(model_calls), \
            patch.object(main, "RECEIPT_DIR", Path(folder)), \
            patch.object(policy_review, "ExpenseMCPClient", client), \
            patch.object(policy_review, "datetime", frozen_clock(date.fromisoformat(case["as_of"]))):
        receipt_id = uuid4()
        (Path(folder) / receipt_id.hex).write_bytes(receipt)

        pages = main.read_saved_receipt(receipt_id.hex)
        changes = interpret_claim_message(case["message"])
        state = DraftState(
            id=uuid4(), receipt_id=receipt_id, claimed_paise=changes.claimed_paise,
            category=changes.category, description=changes.description or "", pages=pages,
        )
        draft = draft_response(state, [DraftMessage(revision=1, role="employee", content=case["message"])])

        def first(field: str):
            return next((getattr(p, field) for p in pages if getattr(p, field)), None)

        total = first("total")
        out["extracted"] = {
            "total": total.total_as_written if total else None,
            "date": first("receipt_date").value if first("receipt_date") else None,
            "number": first("reference_number").value if first("reference_number") else None,
            "vendor": first("vendor").value if first("vendor") else None,
        }
        out["amount"] = changes.claimed_amount
        out["flagged"] = bool(agent_runner._inspect_draft_grounding(draft).injection_flags)
        out["expense_id"] = out["branch_id"] = None

        if draft.status != "ready_for_policy":
            out["outcome"] = "fix" if draft.status == "needs_correction" else "ask"
        elif out["flagged"]:
            out["outcome"] = "human_review"
        else:
            await _check_policy(draft, client, out)

    out["tool_calls"] = tool_calls
    out["model_calls"] = model_calls[0]
    out["seconds"] = round(time.perf_counter() - started, 1)
    return out


async def _check_policy(draft, client, out: dict) -> None:
    """Mirror the web page: run the agent first, and fall back to resolve-policy if it fails."""
    inputs, review = None, None
    try:
        runner = agent_runner.ExpenseClaimAgentRunner(mcp_client_factory=client, persist_checkpoints=False)
        async for event in runner.stream_run(draft):
            if event["type"] == "tool_call":
                out["agent_tools"].append(event["tool"])
            if event["type"] == "thought":
                out["agent"] = "model_fallback"
            if event["type"] == "result":
                run = event["agent_run"]
                inputs, review = run["resolved_inputs"], run["policy_review"]
        if out["agent"] == "not_run":
            out["agent"] = "ok"
    except Exception as exc:  # the web page catches this and uses the fallback below
        out["agent"] = f"crashed: {type(exc).__name__}"
        out["agent_error"] = str(exc)[:500]
        with patch.object(main, "load_claim_draft", lambda _: draft):
            data = await main.resolve_draft_policy(draft.id, draft.revision, None)
        out["fallback_actions"], out["asked_for"] = data["agent_actions"], data["next_field"]
        inputs = data["inputs"]
        review = data["result"].model_dump(mode="json") if data["result"] else None

    inputs = inputs or {}
    out["expense_id"], out["branch_id"] = inputs.get("expense_id"), inputs.get("branch_id")
    if review is None:
        out["outcome"] = "ask"
    else:
        out["outcome"] = {"passed": "ready", "escalated": "escalate",
                          "needs_correction": "fix", "pending": "ask"}[review["status"]]
        if out["outcome"] == "ready" and (review.get("budget") or {}).get("status") != "within_budget":
            out["outcome"] = "ask"
