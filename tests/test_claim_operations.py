import asyncio
import unittest
from contextlib import contextmanager
from datetime import date
from unittest.mock import MagicMock, patch

from apps.mcp.schemas import ExpensePolicyResult
from apps.mcp.server import create_mcp_server


def _sample_payload(**overrides):
    today = date.today()
    data = {
        "branch_id": 10,
        "staff_id": 42,
        "employee_name": "Asha Rao",
        "employee_code": "EMP042",
        "designation": "Branch Manager",
        "bill_date": today.isoformat(),
        "bill_number": "INV-2026-001",
        "bill_amount": 1580.0,
        "expense_claim_month": today.month,
        "expense_claim_year": today.year,
        "created_by": "asha@example.com",
        "created_by_role": "branch_manager",
        "remarks": "Monthly conveyance",
        "line_items": [
            {
                "expense_group": "Travel",
                "expense_type": "Conveyance",
                "line_item": "Local cab",
                "quantity": 1,
                "line_item_amount": 1580.0,
            }
        ],
        "attachments": {
            "bucket": "expense-receipts-dev",
            "path": "claims/2026/12",
            "bill": "bill.pdf",
            "voucher": "voucher.pdf",
            "conveyance_statement": "conveyance.pdf",
            "expense_summary": "summary.pdf",
        },
    }
    data.update(overrides)
    return data


class ClaimOperationsTests(unittest.TestCase):
    def setUp(self):
        self.session = MagicMock()
        self.server = create_mcp_server()
        session_patch = patch("apps.mcp.config.get_write_session_factory", return_value=lambda: self.session)
        session_patch.start()
        self.addCleanup(session_patch.stop)

        @contextmanager
        def read_session():
            yield self.session

        read_patch = patch("apps.mcp.claim_operations.get_read_only_session", read_session)
        read_patch.start()
        self.addCleanup(read_patch.stop)

    def call_tool(self, name, arguments):
        return asyncio.run(self.server.call_tool(name, arguments)).structured_content

    @patch("apps.mcp.claim_operations.claim_queries.create_claim_atomic", return_value=(101, "EXP-2026-12-000101"))
    @patch("apps.mcp.claim_operations.fetch_expense_policy", return_value=ExpensePolicyResult(
        found=True, expense_name="Travel", remaining_amount=100000,
        approval_workflow=[{"approval_level": 1, "approver_role_id": "finance_l1"}],
    ))
    @patch("apps.mcp.claim_operations.claim_queries.find_duplicate_claim", return_value=None)
    def test_create_claim_success(self, _dup, _policy, _create) -> None:
        body = self.call_tool("create_claim", {"claim": _sample_payload()})
        self.assertTrue(body["ok"])
        self.assertEqual(body["claim_id"], 101)
        self.assertEqual(body["expense_claim_number"], "EXP-2026-12-000101")
        self.assertEqual(body["status"], "draft")
        self.assertFalse(body["budget_exceeded"])
        self.assertEqual(body["next_approval_role"], "finance_l1")
        self.assertEqual(body["findings"], [])
        self.assertTrue(body["trace_id"])

    @patch("apps.mcp.claim_operations.claim_queries.create_claim_atomic", return_value=(102, "EXP-2026-12-000102"))
    @patch("apps.mcp.claim_operations.fetch_expense_policy", return_value=ExpensePolicyResult(
        found=True, expense_name="Travel", remaining_amount=0, budget_exception_role_id=9,
    ))
    @patch("apps.mcp.claim_operations.claim_queries.find_duplicate_claim", return_value=None)
    def test_create_claim_budget_exceeded_routes_to_exception_role(self, _dup, _policy, _create) -> None:
        body = self.call_tool("create_claim", {"claim": _sample_payload()})
        self.assertTrue(body["ok"])
        self.assertTrue(body["budget_exceeded"])
        self.assertEqual(body["sub_status"], "budget_exceeded")
        self.assertEqual(body["next_approval_role"], "9")

    @patch("apps.mcp.claim_operations.claim_queries.create_claim_atomic", return_value=(103, "EXP-2026-12-000103"))
    @patch("apps.mcp.claim_operations.fetch_expense_policy", return_value=ExpensePolicyResult(
        found=True, expense_name="Travel", remaining_amount=100000,
        approval_workflow=[{"approval_level": 1, "approver_role_id": "finance_l1"}],
    ))
    @patch("apps.mcp.claim_operations.claim_queries.find_duplicate_claim", return_value=None)
    def test_create_claim_bill_only_saves_as_draft(self, _dup, _policy, _create) -> None:
        payload = _sample_payload(
            attachments={
                "bucket": "expense-receipts-dev",
                "path": "claims/2026/12",
                "bill": "bill.pdf",
            }
        )
        body = self.call_tool("create_claim", {"claim": payload})
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"], "draft")
        self.assertEqual(body["findings"], [])

    @patch("apps.mcp.claim_operations.claim_queries.create_claim_atomic", return_value=(104, "EXP-2026-12-000104"))
    @patch("apps.mcp.claim_operations.fetch_expense_policy", return_value=ExpensePolicyResult(
        found=True, expense_name="Travel", remaining_amount=100000,
        approval_workflow=[{"approval_level": 1, "approver_role_id": "finance_l1"}],
    ))
    @patch("apps.mcp.claim_operations.claim_queries.find_duplicate_claim", return_value=None)
    def test_create_claim_without_any_attachment_marks_needs_fix(self, _dup, _policy, _create) -> None:
        payload = _sample_payload(
            attachments={
                "bucket": "expense-receipts-dev",
                "path": "claims/2026/12",
            }
        )
        body = self.call_tool("create_claim", {"claim": payload})
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"], "needs_fix")
        self.assertEqual(len(body["findings"]), 1)

    @patch("apps.mcp.claim_operations.claim_queries.find_duplicate_claim", return_value=88)
    def test_create_claim_duplicate_returns_conflict(self, _dup) -> None:
        body = self.call_tool("create_claim", {"claim": _sample_payload()})
        self.assertFalse(body["ok"])
        self.assertEqual(body["error_code"], "conflict")
        self.assertIn("88", body["error_message"])
        self.session.rollback.assert_called_once()

    @patch(
        "apps.mcp.claim_operations.claim_queries.get_claim_status_from_view",
        return_value={
            "claim_id": 101,
            "status": "submitted",
            "derived_status": "pending_l1",
            "current_approval_level": 1,
            "next_approver_role_id": "finance_l1",
            "pending_role_name": "Finance L1",
            "budget_exceeded": False,
        },
    )
    def test_get_claim_status(self, _status) -> None:
        body = self.call_tool("get_claim_status", {"claim_id": 101})
        self.assertTrue(body["ok"])
        self.assertEqual(body["pending_role_name"], "Finance L1")

    @patch(
        "apps.mcp.claim_operations.claim_queries.get_claim_by_id",
        return_value={
            "id": 101,
            "expense_claim_number": "EXP-2026-12-000101",
            "branch_id": 10,
            "expense_claim_status": "submitted",
            "expense_claim_sub_status": None,
            "next_approval_role": "finance_l1",
        },
    )
    def test_submit_claim_is_idempotent(self, _get) -> None:
        body = self.call_tool("submit_claim", {"claim_id": 101, "actor": "asha@example.com"})
        self.assertTrue(body["ok"])
        self.assertEqual(body["status"], "submitted")
