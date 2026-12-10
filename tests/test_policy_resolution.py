import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from apps.api.auth import AuthenticatedUser, get_current_user
from apps.api.main import app
from apps.api.policy_review import PolicyReview


class ResolutionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._user = AuthenticatedUser(
            user_id=101,
            user_name="test.admin",
            email="test.admin@example.com",
            full_name="Test Admin",
            role_name="Admin Manager",
            roles=["Admin Manager"],
            branch_scope="all",
        )
        app.dependency_overrides[get_current_user] = lambda: self._user

    def tearDown(self) -> None:
        app.dependency_overrides.clear()

    def test_confirmation_saves_reviewed_inputs(self):
        draft = SimpleNamespace(claimed_paise=100000)
        result = PolicyReview(status="passed", message="Checked",
                              budget={"status": "within_budget", "message": "Within budget"})
        with patch("apps.api.main.load_claim_draft", return_value=draft), \
             patch("apps.api.main.check_policy", return_value=result), \
             patch("apps.api.main.confirm_review", autospec=True, return_value={"saved": True}) as save:
            response = TestClient(app).post(f"/claims/drafts/{uuid4()}/confirm-review", json={
                "revision": 1, "expense_id": 59, "branch_id": 377, "receipt_date": "2025-12-28",
                "confirmation": "Confirm draft", "reviewed_budget": "Within budget",
            })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(save.call_args.args[-1]["branch_id"], 377)
