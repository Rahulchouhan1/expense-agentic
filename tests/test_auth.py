import asyncio
import unittest
from contextlib import contextmanager
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from apps.api.auth import (
    AuthenticatedUser,
    AuthenticationError,
    BranchSummary,
    authenticate_user,
    get_current_user,
    load_user_context,
)
from apps.api.claim_drafts import DraftMessage, DraftState, draft_response
from apps.api.claim_threads import prepare_creation
from apps.api.main import app
from apps.api.policy_review import BudgetReview, PolicyReview
from apps.mcp.schemas import ClaimMutationToolResult, PolicyOptions
from packages.documents.voucher import FieldEvidence, PageReceipt, TotalEvidence


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeDB:
    def __init__(self, handler):
        self._handler = handler
        self.queries = []

    def execute(self, sql, params=()):
        self.queries.append((sql, params))
        return _FakeResult(self._handler(sql, params))


class AuthAndBranchTests(unittest.TestCase):
    def tearDown(self) -> None:
        app.dependency_overrides.clear()

    def test_unauthenticated_endpoints_require_login(self) -> None:
        client = TestClient(app)
        self.assertEqual(client.get("/auth/me").status_code, 401)
        self.assertEqual(client.get("/claims/drafts").status_code, 401)
        self.assertEqual(client.get("/claims/policy-options").status_code, 401)

    def test_authenticate_user_verifies_argon2_and_blocks_inactive(self) -> None:
        ph = PasswordHasher()
        hashed = ph.hash("SecretPass123!")

        def handler(sql, params):
            if "FROM iam_app_sign_in_policy" in sql:
                return [{"is_web_login_allowed": True, "access_token_lifetime_in_seconds": 3600,
                         "is_user_block_enabled": True, "max_number_of_login_attempts_allowed": 3,
                         "first_time_block_interval_in_seconds": 300}]
            if "FROM iam_users" in sql and "lower(user_name)" in sql:
                return [{"id": 7, "user_name": "hub.blr", "email": "hub@example.com",
                         "is_active": True, "is_blocked": False, "blocked_till": None, "incorrect_attempt_count": 0}]
            if "FROM iam_users_password" in sql:
                return [{"password": hashed, "is_temporary_password": False}]
            if "FROM iam_users" in sql and "WHERE id = %s" in sql:
                return [{"id": 7, "user_name": "hub.blr", "first_name": "Asha", "last_name": "Rao",
                         "email": "hub@example.com", "mobile": "9999999999",
                         "is_active": True, "is_blocked": False, "blocked_till": None}]
            if "FROM iam_user_role_mapping" in sql:
                return [{"role_id": 7, "role_name": "hub_incharge"}]
            if "FROM opera_staff" in sql:
                return [{"id": 42, "first_name": "Asha", "last_name": "Rao", "role": "hub_incharge",
                         "staff_type": "others", "staff_code": "STF42", "employee_code": "EMP042"}]
            if "FROM opera_branch_staff_mapping" in sql:
                return [{"id": 105, "name": "BLR Central", "code": "BLRC"}]
            return []

        fake_db = _FakeDB(handler)

        @contextmanager
        def fake_connect():
            yield fake_db

        with patch("apps.api.auth.connect", fake_connect):
            user, ttl = authenticate_user("hub.blr", "SecretPass123!")
            self.assertEqual(ttl, 3600)
            self.assertEqual(user.user_id, 7)
            self.assertEqual(user.role_name, "hub_incharge")
            self.assertEqual(user.staff_id, 42)
            self.assertEqual(user.employee_code, "EMP042")
            self.assertEqual(user.branch_scope, "single")
            self.assertEqual(user.default_branch_id, 105)

            with self.assertRaises(AuthenticationError):
                authenticate_user("hub.blr", "WrongPassword")

    def test_load_user_context_manager_multiple_branches(self) -> None:
        def handler(sql, params):
            if "FROM iam_users_password" in sql:
                return [{"is_temporary_password": True}]
            if "FROM iam_users" in sql:
                return [{"id": 20, "user_name": "cm.north", "first_name": "Vikram", "last_name": "Singh",
                         "email": "vikram@example.com", "mobile": "8888888888",
                         "is_active": True, "is_blocked": False, "blocked_till": None}]
            if "FROM iam_user_role_mapping" in sql:
                return [{"role_id": 22, "role_name": "cluster_manager"}]
            if "FROM opera_staff" in sql:
                return []
            if "FROM opera_managers" in sql:
                return [{"id": 9, "employee_code": "MGR09", "name": "Vikram Singh", "designation": "Cluster Manager"}]
            if "FROM opera_branch" in sql:
                return [
                    {"id": 11, "name": "Hub A", "code": "HA"},
                    {"id": 12, "name": "Hub B", "code": "HB"},
                ]
            return []

        user = load_user_context(_FakeDB(handler), 20)
        self.assertIsNotNone(user)
        self.assertEqual(user.branch_scope, "assigned")
        self.assertIsNone(user.default_branch_id)
        self.assertEqual([b.id for b in user.branches], [11, 12])
        self.assertTrue(user.can_access_branch(11))
        self.assertFalse(user.can_access_branch(999))
        self.assertTrue(user.is_temporary_password)

    def test_login_sets_cookie_and_scopes_policy_options(self) -> None:
        staff_user = AuthenticatedUser(
            user_id=7,
            user_name="hub.blr",
            email="hub@example.com",
            full_name="Asha Rao",
            role_name="hub_incharge",
            roles=["hub_incharge"],
            staff_id=42,
            employee_code="EMP042",
            designation="hub_incharge",
            branches=[BranchSummary(id=105, name="BLR Central", code="BLRC")],
            default_branch_id=105,
            selected_branch_id=105,
            branch_scope="single",
        )
        client = TestClient(app)
        with patch("apps.api.routes.auth.authenticate_user", return_value=(staff_user, 3600)):
            resp = client.post("/auth/login", json={"username": "hub.blr", "password": "secret"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["default_branch_id"], 105)
            self.assertIn("expense_session=", resp.headers.get("set-cookie", ""))

        app.dependency_overrides[get_current_user] = lambda: staff_user
        full_options = PolicyOptions(
            expenses=[{"id": 4, "name": "Travel Expenses"}],
            branches=[{"id": 105, "name": "BLR Central"}, {"id": 200, "name": "Other Hub"}],
        )
        with patch("apps.api.main.policy_options", return_value=full_options):
            opt_resp = client.get("/claims/policy-options")
            self.assertEqual(opt_resp.status_code, 200)
            self.assertEqual(opt_resp.json()["branches"], [{"id": 105, "name": "BLR Central"}])

    def test_draft_ownership_blocks_other_users(self) -> None:
        other_draft = draft_response(
            DraftState(id=uuid4(), receipt_id=uuid4(), claimed_paise=50000, user_id=999, pages=[]),
            [],
        )
        current_user = AuthenticatedUser(
            user_id=7, user_name="hub.blr", full_name="Asha", role_name="hub_incharge",
            branches=[BranchSummary(id=105, name="BLR Central")], default_branch_id=105, branch_scope="single",
        )
        app.dependency_overrides[get_current_user] = lambda: current_user
        client = TestClient(app)
        with patch("apps.api.main.get_draft", return_value=other_draft):
            resp = client.get(f"/claims/drafts/{other_draft.id}")
            self.assertEqual(resp.status_code, 403)

    def test_prepare_creation_uses_authenticated_user_metadata(self) -> None:
        today = date.today()
        page = PageReceipt(
            page_number=1,
            source="gemini",
            total=TotalEvidence(total_as_written="500.00", evidence="Total: 500.00"),
            receipt_date=FieldEvidence(value=today.isoformat(), evidence=f"Date: {today.isoformat()}"),
            reference_number=FieldEvidence(value="INV-99", evidence="Inv: INV-99"),
        )
        draft = draft_response(
            DraftState(id=uuid4(), receipt_id=uuid4(), claimed_paise=50000, category="Travel", branch_id=105, pages=[page]),
            [DraftMessage(role="employee", content="Travel"), DraftMessage(role="assistant", content="Draft review confirmed for INR 500.00")],
        )
        user = AuthenticatedUser(
            user_id=7,
            user_name="hub.blr",
            email="asha@bscxpress.com",
            full_name="Asha Rao",
            role_name="hub_incharge",
            roles=["hub_incharge"],
            staff_id=42,
            employee_code="EMP042",
            designation="hub_incharge",
            branches=[BranchSummary(id=105, name="BLR Central")],
            default_branch_id=105,
            branch_scope="single",
        )
        mock_pool = MagicMock()
        mock_pool.list_tools_for_llm = AsyncMock(return_value=[{"name": "create_claim"}])
        mock_pool.call_tool = AsyncMock(
            return_value=MagicMock(
                ok=True,
                data=ClaimMutationToolResult(
                    ok=True, claim_id=777, expense_claim_number="EXP-2026-12-000777", status="draft"
                ).model_dump(),
            )
        )
        thread = [{"revision": 1, "state": {"expense_id": 4, "branch_id": 105, "receipt_date": today.isoformat()}, "messages": []}]
        review = PolicyReview(
            status="passed",
            expense_name="Travel",
            expense_group="Travel",
            budget=BudgetReview(status="within_budget", message="OK"),
            message="OK",
        )
        with patch("apps.api.claim_threads.read_thread", return_value=thread), \
             patch("apps.api.claim_threads.get_shared_mcp_pool", return_value=mock_pool), \
             patch("apps.api.claim_threads.check_policy", AsyncMock(return_value=review)), \
             patch("apps.api.claim_threads.ask_creation_question", return_value=MagicMock(line_item="Cab fare")), \
             patch("apps.api.claim_threads.reserve_creation", return_value=True), \
             patch("apps.api.claim_threads.store_creation"), \
             patch("apps.api.claim_threads.save_thread"):
            msg = asyncio.run(prepare_creation(draft, None, user=user))

        self.assertIn("EXP-2026-12-000777", msg)
        claim_payload = mock_pool.call_tool.call_args.args[1]["claim"]
        self.assertEqual(claim_payload["created_by"], "asha@bscxpress.com")
        self.assertEqual(claim_payload["created_by_role"], "hub_incharge")
        self.assertEqual(claim_payload["staff_id"], 42)
        self.assertEqual(claim_payload["employee_name"], "Asha Rao")
        self.assertEqual(claim_payload["employee_code"], "EMP042")
        self.assertEqual(claim_payload["designation"], "hub_incharge")
        self.assertEqual(claim_payload["branch_id"], 105)
