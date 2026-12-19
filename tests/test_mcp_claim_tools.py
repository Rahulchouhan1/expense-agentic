import asyncio
import unittest
from contextlib import contextmanager
from datetime import date
from unittest.mock import MagicMock, patch

from apps.mcp.observability import log_tool_audit


class MCPClaimToolsTests(unittest.TestCase):
    def test_registered_mcp_claim_tools_use_database_transactions(self):
        from apps.mcp.schemas import ClaimMutationToolResult, ClaimStatusToolResult
        from apps.mcp.server import create_mcp_server
        server = create_mcp_server()
        session = MagicMock()
        response = ClaimMutationToolResult(ok=True, claim_id=101, expense_claim_number="EXP-101", status="draft")
        claim = {
            "branch_id": 10, "bill_date": date.today().isoformat(), "bill_number": "TEST-101",
            "bill_amount": 100, "expense_claim_month": date.today().month,
            "expense_claim_year": date.today().year, "created_by": "test@example.com",
            "created_by_role": "employee",
            "line_items": [{"expense_group": "Travel", "expense_type": "Travel", "line_item": "Cab", "quantity": 1, "line_item_amount": 100}],
            "attachments": {"bucket": "test", "path": "test", "bill": "test.pdf"},
        }
        with patch("apps.mcp.config.get_write_session_factory", return_value=lambda: session), \
             patch("apps.mcp.claim_operations.create_claim", return_value=response) as create, \
             patch("apps.mcp.claim_operations.submit_claim", return_value=response.model_copy(update={"status": "submitted"})) as submit, \
             patch("apps.mcp.claim_operations.update_claim", return_value=response) as update:
            created = asyncio.run(server.call_tool("create_claim", {"claim": claim, "trace_id": "create-test"}))
            submitted = asyncio.run(server.call_tool("submit_claim", {"claim_id": 101, "actor": "test"}))
            updated = asyncio.run(server.call_tool("update_claim", {"claim_id": 101, "modified_by": "test", "remarks": "updated"}))
            empty = asyncio.run(server.call_tool("update_claim", {"claim_id": 101, "modified_by": "test"}))
        self.assertEqual(created.structured_content["claim_id"], 101)
        self.assertEqual(created.structured_content["trace_id"], "create-test")
        self.assertEqual(submitted.structured_content["status"], "submitted")
        self.assertTrue(updated.structured_content["ok"])
        self.assertEqual(empty.structured_content["error_code"], "empty_update")
        self.assertEqual(session.commit.call_count, 3)
        self.assertEqual(session.close.call_count, 3)
        session.rollback.assert_not_called()
        self.assertEqual(create.call_args.args[0], session)
        self.assertEqual(submit.call_args.kwargs["actor"], "test")
        self.assertEqual(update.call_args.kwargs["payload"].remarks, "updated")

        @contextmanager
        def read_session():
            yield session

        with patch("apps.mcp.claim_operations.get_read_only_session", read_session), \
             patch("apps.mcp.claim_operations.get_claim_status", return_value=ClaimStatusToolResult(ok=True, claim_id=101, status="submitted")):
            status = asyncio.run(server.call_tool("get_claim_status", {"claim_id": 101}))
        self.assertEqual(status.structured_content["status"], "submitted")
        self.assertEqual(session.commit.call_count, 3)

    def test_registered_mcp_claim_error_rolls_back(self):
        from apps.mcp.claim_operations import InvalidClaimStateError
        from apps.mcp.server import create_mcp_server
        session = MagicMock()
        with patch("apps.mcp.config.get_write_session_factory", return_value=lambda: session), \
             patch("apps.mcp.claim_operations.submit_claim", side_effect=InvalidClaimStateError("Invalid state")):
            result = asyncio.run(create_mcp_server().call_tool("submit_claim", {"claim_id": 101, "actor": "test"}))
        self.assertFalse(result.structured_content["ok"])
        self.assertEqual(result.structured_content["error_code"], "conflict")
        session.rollback.assert_called_once()
        session.close.assert_called_once()
        session.commit.assert_not_called()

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
