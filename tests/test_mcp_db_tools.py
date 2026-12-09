import asyncio
import unittest
from datetime import date

try:
    from apps.mcp.db_queries import (
        ScopeViolationError,
        check_claim_duplicate,
        fetch_claim_details,
        fetch_expense_policy,
    )
    from apps.mcp.server import mcp

    HAS_MCP = True
except ImportError:
    HAS_MCP = False


class _FakeResult:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows

    def mappings(self) -> "_FakeResult":
        return self

    def first(self) -> dict | None:
        return self._rows[0] if self._rows else None

    def all(self) -> list[dict]:
        return self._rows


class _SequenceSession:
    def __init__(self, responses: list[list[dict]]) -> None:
        self._responses = list(responses)

    def execute(self, _stmt, _params=None) -> _FakeResult:
        return _FakeResult(self._responses.pop(0))


@unittest.skipUnless(HAS_MCP, "MCP dependencies not installed")
class MCPDatabaseToolsTests(unittest.TestCase):
    def test_mcp_server_registers_all_tools_resources_and_prompts(self) -> None:
        tools = asyncio.run(mcp.list_tools())
        names = {t.name for t in tools}
        self.assertEqual(
            names,
            {
                "get_claim_details",
                "check_duplicate",
                "get_expense_policy",
                "get_expense_policy_options",
                "create_claim",
                "get_claim_status",
                "submit_claim",
                "update_claim",
            },
        )
        for tool in tools:
            self.assertTrue(tool.description and len(tool.description.strip()) > 20)

        resources = asyncio.run(mcp.list_resources())
        self.assertIn("expense://policy/rules", {str(r.uri) for r in resources})

        prompts = asyncio.run(mcp.list_prompts())
        self.assertIn("triage_expense_claim", {p.name for p in prompts})

    def test_fetch_claim_details_found(self) -> None:
        session = _SequenceSession(
            [
                [
                    {
                        "id": 3740,
                        "expense_claim_number": "EXP-2025-02-003740",
                        "branch_id": 11,
                        "bill_date": date(2025, 2, 28),
                        "bill_number": "3295",
                        "bill_amount": 1580.0,
                        "expense_claim_status": "draft",
                        "expense_claim_sub_status": None,
                        "next_approval_role": "finance_l1",
                        "employee_name": "Asha Rao",
                        "employee_code": "EMP042",
                    }
                ],
                [
                    {
                        "id": 1,
                        "expense_group": "Travel",
                        "expense_type": "Conveyance",
                        "line_item": "Local cab",
                        "quantity": 1,
                        "line_item_amount": 1580.0,
                        "vendor_id": None,
                        "vendor_type": None,
                    }
                ],
                [
                    {
                        "bucket": "expense-receipts-dev",
                        "path": "claims/2025/02",
                        "bill": "bill.pdf",
                        "voucher": "voucher.pdf",
                        "conveyance_statement": "conveyance.pdf",
                        "expense_summary": "summary.pdf",
                        "erf_form_file": None,
                        "cancel_cheque": None,
                    }
                ],
            ]
        )
        res = fetch_claim_details(session, 3740, authorized_claim_id=3740)
        self.assertTrue(res.found)
        self.assertEqual(res.expense_claim_number, "EXP-2025-02-003740")
        self.assertEqual(len(res.line_items), 1)
        self.assertEqual(len(res.attachments), 1)

    def test_fetch_claim_details_scope_violation(self) -> None:
        session = _SequenceSession([])
        with self.assertRaises(ScopeViolationError):
            fetch_claim_details(session, 999, authorized_claim_id=3740)

    def test_check_claim_duplicate_exact_and_near(self) -> None:
        exact_session = _SequenceSession(
            [[{"id": 55, "expense_claim_number": "EXP-2025-02-000055", "expense_claim_status": "submitted"}]]
        )
        exact = check_claim_duplicate(
            exact_session,
            branch_id=11,
            bill_number="3295",
            bill_date=date(2025, 2, 28),
            bill_amount=500.0,
        )
        self.assertTrue(exact.is_duplicate)
        self.assertEqual(exact.matches[0].id, 55)
        self.assertEqual(exact.matches[0].expense_claim_status, "submitted")

        near_session = _SequenceSession(
            [[], [{"id": 56, "expense_claim_number": "EXP-2025-02-000056", "expense_claim_status": "draft"}]]
        )
        near = check_claim_duplicate(
            near_session,
            branch_id=11,
            bill_number="9999",
            bill_date=date(2025, 2, 28),
            bill_amount=500.0,
        )
        self.assertFalse(near.is_duplicate)
        self.assertTrue(near.is_near_duplicate)

    def test_fetch_expense_policy(self) -> None:
        session = _SequenceSession(
            [
                [
                    {
                        "expense_id": 59,
                        "expense_name": "Conveyance",
                        "expense_category": "Travel",
                        "budget_type": "monthly",
                        "initiator_role_id": "branch_manager",
                        "is_vendor_required": False,
                        "budget_exception_role_id": 9,
                    }
                ],
                [
                    {
                        "branch_id": 58,
                        "branch_name": "Mumbai Central",
                        "allocated_amount": 10000.0,
                        "utilized_amount": 2500.0,
                    }
                ],
                [
                    {"approval_level": 1, "approver_role_id": "branch_head"},
                    {"approval_level": 2, "approver_role_id": "finance_l1"},
                ],
            ]
        )
        policy = fetch_expense_policy(
            session,
            expense_type="Conveyance",
            branch_id=58,
            fiscal_year="2025-2026",
            month=1,
        )
        self.assertTrue(policy.found)
        self.assertEqual(policy.branch_name, "Mumbai Central")
        self.assertEqual(policy.initiator_role_id, "branch_manager")
        self.assertEqual(policy.remaining_amount, 7500.0)
        self.assertEqual(policy.budget_exception_role_id, 9)
        self.assertEqual([w.approver_role_id for w in policy.approval_workflow], ["branch_head", "finance_l1"])
