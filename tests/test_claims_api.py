import unittest
from datetime import date
from unittest.mock import patch

try:
    from fastapi.testclient import TestClient
    from apps.api.db import get_db
    from apps.api.opera_app import app

    HAS_FASTAPI = True
except ImportError:
    HAS_FASTAPI = False


class _DummySession:
    pass


def _override_db():
    yield _DummySession()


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


@unittest.skipUnless(HAS_FASTAPI, "FastAPI dependencies not installed")
class ClaimsApiTests(unittest.TestCase):
    def setUp(self) -> None:
        app.dependency_overrides[get_db] = _override_db
        self.client = TestClient(app)

    def tearDown(self) -> None:
        app.dependency_overrides.clear()

    def test_openapi_has_expected_paths(self) -> None:
        paths = app.openapi()["paths"]
        self.assertIn("/claims/preview", paths)
        self.assertIn("/claims", paths)
        self.assertIn("/claims/{claim_id}/status", paths)
        self.assertIn("/claims/{claim_id}/submit", paths)
        self.assertIn("/claims/{claim_id}", paths)

    @patch("apps.api.services.claim_service.claims_repo.create_claim_atomic", return_value=(101, "EXP-2026-12-000101"))
    @patch("apps.api.services.claim_service.policy_repo.evaluate_budget_and_approver", return_value=(False, "finance_l1"))
    @patch("apps.api.services.claim_service.claims_repo.find_duplicate_claim", return_value=None)
    def test_create_claim_success(self, _dup, _policy, _create) -> None:
        resp = self.client.post("/claims", json=_sample_payload())
        self.assertEqual(resp.status_code, 201)
        body = resp.json()
        self.assertEqual(body["claim_id"], 101)
        self.assertEqual(body["expense_claim_number"], "EXP-2026-12-000101")
        self.assertEqual(body["status"], "draft")
        self.assertFalse(body["budget_exceeded"])
        self.assertEqual(body["next_approval_role"], "finance_l1")
        self.assertEqual(body["findings"], [])
        self.assertTrue(resp.headers.get("X-Trace-Id"))

    @patch("apps.api.services.claim_service.claims_repo.create_claim_atomic", return_value=(102, "EXP-2026-12-000102"))
    @patch("apps.api.services.claim_service.policy_repo.evaluate_budget_and_approver", return_value=(True, "9"))
    @patch("apps.api.services.claim_service.claims_repo.find_duplicate_claim", return_value=None)
    def test_create_claim_budget_exceeded_routes_to_exception_role(self, _dup, _policy, _create) -> None:
        resp = self.client.post("/claims", json=_sample_payload())
        self.assertEqual(resp.status_code, 201)
        body = resp.json()
        self.assertTrue(body["budget_exceeded"])
        self.assertEqual(body["sub_status"], "budget_exceeded")
        self.assertEqual(body["next_approval_role"], "9")

    @patch("apps.api.services.claim_service.claims_repo.create_claim_atomic", return_value=(103, "EXP-2026-12-000103"))
    @patch("apps.api.services.claim_service.policy_repo.evaluate_budget_and_approver", return_value=(False, "finance_l1"))
    @patch("apps.api.services.claim_service.claims_repo.find_duplicate_claim", return_value=None)
    def test_create_claim_bill_only_saves_as_draft(self, _dup, _policy, _create) -> None:
        payload = _sample_payload(
            attachments={
                "bucket": "expense-receipts-dev",
                "path": "claims/2026/12",
                "bill": "bill.pdf",
            }
        )
        resp = self.client.post("/claims", json=payload)
        self.assertEqual(resp.status_code, 201)
        body = resp.json()
        self.assertEqual(body["status"], "draft")
        self.assertEqual(body["findings"], [])

    @patch("apps.api.services.claim_service.claims_repo.create_claim_atomic", return_value=(104, "EXP-2026-12-000104"))
    @patch("apps.api.services.claim_service.policy_repo.evaluate_budget_and_approver", return_value=(False, "finance_l1"))
    @patch("apps.api.services.claim_service.claims_repo.find_duplicate_claim", return_value=None)
    def test_create_claim_without_any_attachment_marks_needs_fix(self, _dup, _policy, _create) -> None:
        payload = _sample_payload(
            attachments={
                "bucket": "expense-receipts-dev",
                "path": "claims/2026/12",
            }
        )
        resp = self.client.post("/claims", json=payload)
        self.assertEqual(resp.status_code, 201)
        body = resp.json()
        self.assertEqual(body["status"], "needs_fix")
        self.assertEqual(len(body["findings"]), 1)

    @patch("apps.api.services.claim_service.claims_repo.find_duplicate_claim", return_value=88)
    def test_create_claim_duplicate_returns_409(self, _dup) -> None:
        resp = self.client.post("/claims", json=_sample_payload())
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(resp.json()["detail"]["existing_claim_id"], 88)

    @patch(
        "apps.api.services.claim_service.policy_repo.get_claim_status_from_view",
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
        resp = self.client.get("/claims/101/status")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["pending_role_name"], "Finance L1")

    @patch(
        "apps.api.services.claim_service.claims_repo.get_claim_by_id",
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
        resp = self.client.post("/claims/101/submit", headers={"X-Actor": "asha@example.com"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "submitted")
