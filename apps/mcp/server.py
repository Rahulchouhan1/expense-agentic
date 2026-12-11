"""MCPServer exposing Database Tools, API Tools, Resources, Prompts, and Audit Logging.

Where this sits in the flow:
  Main app (:8000) / Worker (apps/worker/mcp_client.py)
    -> launches or connects to THIS MCP server (`python -m apps.mcp.server`)
    -> Read-only DB tools (get_claim_details, check_duplicate, get_expense_policy_options, get_expense_policy)
       query PostgreSQL using apps/mcp/config.py:get_read_only_session() + apps/mcp/db_queries.py
    -> Mutation/status API tools (create_claim, get_claim_status, submit_claim, update_claim)
       call the Opera Backend (:8001) over HTTP via apps/mcp/api_tools.py:BackendAPIClient
"""
from __future__ import annotations

import asyncio
from datetime import date
import json
import os
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from apps.api.schemas.claims import CreateClaimRequest
from apps.mcp.api_tools import BackendAPIClient
from apps.mcp.config import get_mcp_settings, get_read_only_session
from apps.mcp.db_queries import (
    check_claim_duplicate,
    fetch_claim_details,
    fetch_expense_policy,
    list_policy_options,
)
from apps.mcp.observability import elapsed_ms, log_tool_audit, timed_start
from apps.mcp.schemas import (
    ClaimDetailsResult,
    ClaimMutationToolResult,
    ClaimStatusToolResult,
    DuplicateCheckResult,
    ExpensePolicyResult,
    PolicyOptions,
)


# Keeps one HTTP client per asyncio event loop so MCP API tools reuse keep-alive connections to :8001
_CLIENTS_BY_LOOP: dict[int, BackendAPIClient] = {}


def get_backend_api_client() -> BackendAPIClient:
    """Return a pooled BackendAPIClient bound to the current running event loop."""
    loop_id = id(asyncio.get_running_loop())
    client = _CLIENTS_BY_LOOP.get(loop_id)
    if client is None:
        settings = get_mcp_settings()
        client = BackendAPIClient(
            base_url=settings.EXPENSE_API_BASE_URL,
            timeout_seconds=settings.EXPENSE_API_TIMEOUT_SECONDS,
        )
        _CLIENTS_BY_LOOP[loop_id] = client
    return client


# Registers all MCP resources, prompts, read-only DB tools, and HTTP API tools on one MCPServer instance
def create_mcp_server(name: str | None = None) -> MCPServer:
    """Create and configure MCPServer with expense tools, policy resource, and triage prompt."""
    server_name = name or os.getenv("MCP_SERVER_NAME") or "expense-mcp"
    server = MCPServer(server_name)

    # ------------------------------------------------------------------
    # MCP Resources & Prompts
    # ------------------------------------------------------------------

    @server.resource("expense://policy/rules", mime_type="application/json")
    def expense_policy_rules() -> str:
        """Deterministic expense claim validation rules enforced by packages/domain."""
        return json.dumps(
            {
                "max_bill_age_days": 45,
                "required_documents": "determined dynamically by expense policy (at least one supporting bill/document required)",
                "amount_reconciliation": "bill_amount must equal the sum of line_item_amount values",
                "positive_amounts_required": True,
            },
            indent=2,
        )

    @server.prompt()
    def triage_expense_claim(claim_id: int) -> str:
        """Standard workflow prompt for triaging and submitting an expense claim."""
        return (
            f"Review expense claim {claim_id} using the MCP tools in this order:\n"
            f"1. Call get_claim_details(claim_id={claim_id}) to inspect header, line items, and attachments.\n"
            "2. Call check_duplicate(branch_id, bill_number, bill_date, bill_amount) to verify no duplicate payout.\n"
            "3. Call get_expense_policy(expense_type, branch_id, fiscal_year, month) to check vendor rules, budget, and approvers.\n"
            f"4. Call get_claim_status(claim_id={claim_id}) to confirm current workflow state.\n"
            "5. If all checks pass and status is 'draft', call submit_claim; otherwise report findings for human review."
        )

    # ------------------------------------------------------------------
    # Database Tools (Read-Only Postgres)
    # ------------------------------------------------------------------

    @server.tool()
    def get_claim_details(
        claim_id: Annotated[int, Field(gt=0, description="Numeric primary key ID of the expense claim (opera_expense_claim.id)")],
        trace_id: Annotated[str | None, Field(default=None, description="Optional correlation trace ID")] = None,
    ) -> ClaimDetailsResult:
        """Retrieve complete read-only details for an existing expense claim.

        Use this tool when you need to inspect a claim's header (claim number, bill date,
        bill number, bill amount, status, next approval role, employee), its active line items,
        and its attached document keys (bill, voucher, conveyance_statement, expense_summary).
        """
        t0 = timed_start()
        try:
            settings = get_mcp_settings()
            with get_read_only_session() as session:
                res = fetch_claim_details(
                    session,
                    claim_id,
                    authorized_claim_id=settings.MCP_AUTHORIZED_CLAIM_ID,
                )
            log_tool_audit(
                tool_name="get_claim_details",
                trace_id=trace_id,
                duration_ms=elapsed_ms(t0),
                ok=True,
                claim_id=claim_id,
            )
            return res
        except Exception as exc:
            log_tool_audit(
                tool_name="get_claim_details",
                trace_id=trace_id,
                duration_ms=elapsed_ms(t0),
                ok=False,
                claim_id=claim_id,
                error_code=type(exc).__name__,
            )
            raise

    @server.tool()
    def check_duplicate(
        branch_id: Annotated[int, Field(gt=0, description="Branch ID where the expense was incurred")],
        bill_number: Annotated[str, Field(min_length=1, description="Invoice or bill number printed on the receipt")],
        bill_date: Annotated[date, Field(description="Invoice or bill date in YYYY-MM-DD format")],
        bill_amount: Annotated[float | None, Field(default=None, gt=0, description="Optional bill amount in INR to also detect near-duplicates")] = None,
        trace_id: Annotated[str | None, Field(default=None, description="Optional correlation trace ID")] = None,
    ) -> DuplicateCheckResult:
        """Check whether an expense bill has already been claimed to prevent duplicate payouts.

        Call this tool before creating or submitting a claim. Returns is_duplicate=True for an exact
        (branch_id, bill_number, bill_date) match, or is_near_duplicate=True when bill_amount
        matches another active claim on the same branch and date, along with matching claim IDs and statuses.
        """
        t0 = timed_start()
        try:
            with get_read_only_session() as session:
                res = check_claim_duplicate(
                    session,
                    branch_id=branch_id,
                    bill_number=bill_number,
                    bill_date=bill_date,
                    bill_amount=bill_amount,
                )
            log_tool_audit(
                tool_name="check_duplicate",
                trace_id=trace_id,
                duration_ms=elapsed_ms(t0),
                ok=True,
            )
            return res
        except Exception as exc:
            log_tool_audit(
                tool_name="check_duplicate",
                trace_id=trace_id,
                duration_ms=elapsed_ms(t0),
                ok=False,
                error_code=type(exc).__name__,
            )
            raise

    @server.tool()
    def get_expense_policy_options() -> PolicyOptions:
        """Read configured expense types and active branches for policy lookup."""
        with get_read_only_session() as session:
            return list_policy_options(session)

    @server.tool()
    def get_expense_policy(
        expense_type: Annotated[str, Field(min_length=1, description="Exact expense name from expense_master (e.g. 'Travel Expenses')")],
        branch_id: Annotated[int, Field(gt=0, description="Branch ID for branch-level budget lookup")],
        fiscal_year: Annotated[str, Field(min_length=4, description="Fiscal year string matching expense_budgets.fiscal_year (e.g. '2025-2026')")],
        month: Annotated[int, Field(ge=1, le=12, description="Calendar month number (1-12)")],
        trace_id: Annotated[str | None, Field(default=None, description="Optional correlation trace ID")] = None,
    ) -> ExpensePolicyResult:
        """Look up expense policy rules, active branch budget, and approval hierarchy.

        Use this tool to verify whether a vendor is required (is_vendor_required), who can initiate
        the claim (initiator_role_id), how much branch budget remains (allocated_amount, utilized_amount,
        remaining_amount), the escalation role if budget is exceeded (budget_exception_role_id),
        and the ordered approval workflow levels.
        """
        t0 = timed_start()
        try:
            with get_read_only_session() as session:
                res = fetch_expense_policy(
                    session,
                    expense_type=expense_type,
                    branch_id=branch_id,
                    fiscal_year=fiscal_year,
                    month=month,
                )
            log_tool_audit(
                tool_name="get_expense_policy",
                trace_id=trace_id,
                duration_ms=elapsed_ms(t0),
                ok=True,
            )
            return res
        except Exception as exc:
            log_tool_audit(
                tool_name="get_expense_policy",
                trace_id=trace_id,
                duration_ms=elapsed_ms(t0),
                ok=False,
                error_code=type(exc).__name__,
            )
            raise

    # ------------------------------------------------------------------
    # API Tools (Expense Backend via HTTP)
    # ------------------------------------------------------------------

    @server.tool()
    async def create_claim(
        claim: Annotated[CreateClaimRequest, Field(description="Structured expense claim payload with header, line items, and attachments")],
        trace_id: Annotated[str | None, Field(default=None, description="Optional correlation trace ID")] = None,
    ) -> ClaimMutationToolResult:
        """Create a new expense claim through the Expense Backend (POST /claims).

        Runs deterministic policy checks, duplicate verification, and budget/exception routing,
        then persists header, line items, attachments, and audit history atomically.
        """
        t0 = timed_start()
        res = await get_backend_api_client().create_claim(claim, trace_id=trace_id)
        log_tool_audit(
            tool_name="create_claim",
            trace_id=res.trace_id,
            duration_ms=elapsed_ms(t0),
            ok=res.ok,
            claim_id=res.claim_id,
            error_code=res.error_code,
        )
        return res

    @server.tool()
    async def get_claim_status(
        claim_id: Annotated[int, Field(gt=0, description="Numeric primary key ID of the expense claim")],
        trace_id: Annotated[str | None, Field(default=None, description="Optional correlation trace ID")] = None,
    ) -> ClaimStatusToolResult:
        """Get the current workflow status, pending approver role, and budget_exceeded flag for a claim.

        Calls the Expense Backend status endpoint backed by vw_expense_next_action.
        Use this tool to check where a claim stands in the approval pipeline.
        """
        t0 = timed_start()
        res = await get_backend_api_client().get_claim_status(claim_id, trace_id=trace_id)
        log_tool_audit(
            tool_name="get_claim_status",
            trace_id=res.trace_id,
            duration_ms=elapsed_ms(t0),
            ok=res.ok,
            claim_id=claim_id,
            error_code=res.error_code,
        )
        return res

    @server.tool()
    async def submit_claim(
        claim_id: Annotated[int, Field(gt=0, description="Numeric primary key ID of the draft expense claim to submit")],
        actor: Annotated[str, Field(min_length=1, description="Email or user ID of the person or agent submitting the claim")],
        trace_id: Annotated[str | None, Field(default=None, description="Optional correlation trace ID")] = None,
    ) -> ClaimMutationToolResult:
        """Submit a draft expense claim for approval through the Expense Backend.

        Safe to retry: submitting an already-submitted claim returns the current submitted state
        idempotently. Claims in needs_fix or other non-draft states return ok=False with error_code='conflict'.
        """
        t0 = timed_start()
        res = await get_backend_api_client().submit_claim(claim_id, actor=actor, trace_id=trace_id)
        log_tool_audit(
            tool_name="submit_claim",
            trace_id=res.trace_id,
            duration_ms=elapsed_ms(t0),
            ok=res.ok,
            claim_id=claim_id,
            error_code=res.error_code,
        )
        return res

    @server.tool()
    async def update_claim(
        claim_id: Annotated[int, Field(gt=0, description="Numeric primary key ID of the draft or needs_fix claim to update")],
        modified_by: Annotated[str, Field(min_length=1, description="Email or user ID performing the update")],
        bill_date: Annotated[date | None, Field(default=None, description="Updated bill date in YYYY-MM-DD format")] = None,
        bill_number: Annotated[str | None, Field(default=None, min_length=1, description="Updated bill or invoice number")] = None,
        bill_amount: Annotated[float | None, Field(default=None, gt=0, description="Updated total bill amount in INR")] = None,
        remarks: Annotated[str | None, Field(default=None, description="Updated claim remarks")] = None,
        trace_id: Annotated[str | None, Field(default=None, description="Optional correlation trace ID")] = None,
    ) -> ClaimMutationToolResult:
        """Update editable fields on a draft or needs_fix expense claim via the Expense Backend.

        Only claims in 'draft' or 'needs_fix' status can be updated. Provide at least one field
        among bill_date, bill_number, bill_amount, or remarks.
        """
        t0 = timed_start()
        res = await get_backend_api_client().update_claim(
            claim_id,
            modified_by=modified_by,
            bill_date=bill_date,
            bill_number=bill_number,
            bill_amount=bill_amount,
            remarks=remarks,
            trace_id=trace_id,
        )
        log_tool_audit(
            tool_name="update_claim",
            trace_id=res.trace_id,
            duration_ms=elapsed_ms(t0),
            ok=res.ok,
            claim_id=claim_id,
            error_code=res.error_code,
        )
        return res

    return server


# Create the module-level server and run over stdio (default, spawned by main app) or streamable-http (:8002)
mcp = create_mcp_server()

if __name__ == "__main__":
    transport = get_mcp_settings().MCP_TRANSPORT
    if transport == "streamable-http":
        mcp.run(transport=transport, host="127.0.0.1", port=8002)
    else:
        mcp.run(transport=transport)
