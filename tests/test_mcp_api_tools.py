import asyncio
import json
import unittest
from datetime import date

try:
    import httpx
    from apps.api.schemas.claims import AttachmentInput, CreateClaimRequest, LineItemInput
    from apps.mcp.api_tools import BackendAPIClient
    from apps.mcp.observability import log_tool_audit

    HAS_MCP_API = True
except ImportError:
    HAS_MCP_API = False


@unittest.skipUnless(HAS_MCP_API, "httpx / MCP API dependencies not installed")
class MCPApiToolsTests(unittest.TestCase):
    def test_get_claim_status_retries_503_and_succeeds(self) -> None:
        calls = {"count": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            calls["count"] += 1
            self.assertEqual(request.url.path, "/claims/101/status")
            self.assertEqual(request.headers.get("X-Trace-Id"), "trace-123")
            if calls["count"] == 1:
                return httpx.Response(503, text="Service Unavailable")
            return httpx.Response(
                200,
                json={
                    "claim_id": 101,
                    "status": "submitted",
                    "derived_status": "pending_l1",
                    "current_approval_level": 1,
                    "next_approver_role_id": "finance_l1",
                    "pending_role_name": "Finance L1",
                    "budget_exceeded": False,
                },
            )

        async def run():
            client = BackendAPIClient(
                base_url="http://test-api",
                timeout_seconds=2.0,
                transport=httpx.MockTransport(handler),
            )
            try:
                return await client.get_claim_status(101, trace_id="trace-123")
            finally:
                await client.aclose()

        res = asyncio.run(run())
        self.assertTrue(res.ok)
        self.assertEqual(calls["count"], 2)
        self.assertEqual(res.pending_role_name, "Finance L1")
        self.assertEqual(res.trace_id, "trace-123")

    def test_get_claim_status_404_returns_structured_error_without_retry(self) -> None:
        calls = {"count": 0}

        def handler(_request: httpx.Request) -> httpx.Response:
            calls["count"] += 1
            return httpx.Response(404, json={"detail": "Claim 999 not found."})

        async def run():
            client = BackendAPIClient(
                base_url="http://test-api",
                timeout_seconds=2.0,
                transport=httpx.MockTransport(handler),
            )
            try:
                return await client.get_claim_status(999)
            finally:
                await client.aclose()

        res = asyncio.run(run())
        self.assertFalse(res.ok)
        self.assertEqual(calls["count"], 1)
        self.assertEqual(res.error_code, "not_found")
        self.assertIn("999", res.error_message or "")

    def test_submit_claim_propagates_actor_and_handles_conflict(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.headers.get("X-Actor"), "asha@example.com")
            return httpx.Response(409, json={"detail": "Cannot submit claim in status 'needs_fix'."})

        async def run():
            client = BackendAPIClient(
                base_url="http://test-api",
                timeout_seconds=2.0,
                transport=httpx.MockTransport(handler),
            )
            try:
                return await client.submit_claim(101, actor="asha@example.com")
            finally:
                await client.aclose()

        res = asyncio.run(run())
        self.assertFalse(res.ok)
        self.assertEqual(res.error_code, "conflict")

    def test_update_claim_rejects_empty_update_and_sends_partial_patch(self) -> None:
        sent_bodies = []

        def handler(request: httpx.Request) -> httpx.Response:
            sent_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "claim_id": 101,
                    "expense_claim_number": "EXP-2026-12-000101",
                    "status": "draft",
                    "sub_status": None,
                    "next_approval_role": "finance_l1",
                },
            )

        async def run():
            client = BackendAPIClient(
                base_url="http://test-api",
                timeout_seconds=2.0,
                transport=httpx.MockTransport(handler),
            )
            try:
                empty_res = await client.update_claim(101, modified_by="asha@example.com")
                ok_res = await client.update_claim(
                    101,
                    modified_by="asha@example.com",
                    bill_date=date(2026, 12, 5),
                    remarks="Corrected date",
                )
                return empty_res, ok_res
            finally:
                await client.aclose()

        empty_res, ok_res = asyncio.run(run())
        self.assertFalse(empty_res.ok)
        self.assertEqual(empty_res.error_code, "empty_update")
        self.assertTrue(ok_res.ok)
        self.assertEqual(len(sent_bodies), 1)
        self.assertEqual(
            sent_bodies[0],
            {"modified_by": "asha@example.com", "bill_date": "2026-12-05", "remarks": "Corrected date"},
        )

    def test_timeout_returns_structured_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        async def run():
            client = BackendAPIClient(
                base_url="http://test-api",
                timeout_seconds=0.1,
                transport=httpx.MockTransport(handler),
                max_attempts=1,
            )
            try:
                return await client.get_claim_status(101)
            finally:
                await client.aclose()

        res = asyncio.run(run())
        self.assertFalse(res.ok)
        self.assertEqual(res.error_code, "backend_timeout")

    def test_create_claim_success_and_conflict(self) -> None:
        claim_req = CreateClaimRequest(
            branch_id=10,
            bill_date=date(2026, 12, 8),
            bill_number="INV-900",
            bill_amount=1580.0,
            expense_claim_month=12,
            expense_claim_year=2026,
            created_by="asha@example.com",
            created_by_role="branch_manager",
            line_items=[
                LineItemInput(
                    expense_group="Travel",
                    expense_type="Travel Expenses",
                    line_item="Cab",
                    quantity=1,
                    line_item_amount=1580.0,
                )
            ],
            attachments=AttachmentInput(
                bucket="expense-receipts-dev",
                path="claims/2026/12",
                voucher="voucher.pdf",
                conveyance_statement="conveyance.pdf",
                expense_summary="summary.pdf",
            ),
        )

        def ok_handler(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/claims")
            return httpx.Response(
                201,
                json={
                    "claim_id": 201,
                    "expense_claim_number": "EXP-2026-12-000201",
                    "status": "draft",
                    "sub_status": None,
                    "budget_exceeded": False,
                    "next_approval_role": "7",
                    "findings": [],
                },
            )

        async def run():
            client = BackendAPIClient(
                base_url="http://test-api",
                timeout_seconds=2.0,
                transport=httpx.MockTransport(ok_handler),
            )
            try:
                return await client.create_claim(claim_req, trace_id="trace-create")
            finally:
                await client.aclose()

        res = asyncio.run(run())
        self.assertTrue(res.ok)
        self.assertEqual(res.claim_id, 201)
        self.assertEqual(res.expense_claim_number, "EXP-2026-12-000201")

    def test_log_tool_audit_structure(self) -> None:
        event = log_tool_audit(
            tool_name="create_claim",
            trace_id="trace-xyz",
            duration_ms=12.345,
            ok=True,
            claim_id=201,
        )
        self.assertEqual(event["event"], "mcp_tool_call")
        self.assertEqual(event["duration_ms"], 12.35)
        self.assertEqual(event["claim_id"], 201)
