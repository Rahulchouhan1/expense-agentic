import json
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from fastapi.testclient import TestClient

from apps.api.claim_drafts import DraftState, draft_response
from apps.api.main import app
from apps.api.policy_resolution import match_expense_reply
from apps.api.policy_review import PolicyReview
from apps.mcp.schemas import PolicyOptions
from packages.documents.voucher import PageReceipt


class ResolutionTests(unittest.TestCase):
    def test_short_expense_name_matches_catalog(self):
        options = PolicyOptions(expenses=[{"id": 42, "name": "Housekeeping Expenses"}], branches=[])
        self.assertEqual(match_expense_reply("housekeeping", options), 42)
        self.assertIsNone(match_expense_reply("expenses", options))

    def resolve(self, date_text, branch_id, category='Bus'):
        page = PageReceipt(page_number=1, source="gemini",
            total={"total_as_written": "90", "evidence": "Total 90"},
            receipt_date={"value": date_text, "evidence": date_text},
            additional_fields=[{"label": "Branch", "value": "North", "evidence": "Branch: North"},
                               {"label": "Ticket", "value": "Bus", "evidence": "Bus"}])
        draft = draft_response(DraftState(id=uuid4(), receipt_id=uuid4(), claimed_paise=9000, category=category, pages=[page]), [])
        options = PolicyOptions(expenses=[{"id": 1, "name": "Travel"}], branches=[{"id": 2, "name": "North"}])
        model = MagicMock()
        model.models.generate_content.return_value = SimpleNamespace(text=json.dumps({
            "expense": {"catalog_id": 1, "evidence": "Bus"},
            "branch": {"catalog_id": branch_id, "evidence": "Branch: North"}}))

        @contextmanager
        def client():
            yield model, "test"

        with patch("apps.api.main.load_claim_draft", return_value=draft), \
             patch("apps.api.main.get_policy_options", return_value=options), \
             patch("packages.llm.claim_text.groq_config", return_value=(None, "")), \
             patch("packages.llm.claim_text.open_gemini_client", client), \
             patch("apps.api.main.check_policy", return_value=PolicyReview(status="passed", message="Checked")) as check:
            response = TestClient(app).post(f"/claims/drafts/{draft.id}/resolve-policy?revision=1")
            self.assertEqual(response.status_code, 200, response.text)
            return response.json(), check.await_count

    def test_complete_evidence_runs_policy(self):
        result, calls = self.resolve("28/1/2025", 2)
        self.assertEqual(calls, 1)
        self.assertEqual(result["inputs"]["receipt_date"], "2025-01-28")

    def test_unknown_branch_and_ambiguous_date_require_clarification(self):
        result, calls = self.resolve("3/4/2025", 99)
        self.assertEqual(calls, 0)
        self.assertEqual(result["inputs"], {"expense_id": 1, "branch_id": None, "receipt_date": None})

    def test_receipt_alone_cannot_choose_expense_type(self):
        result, calls = self.resolve("28/1/2025", 2, category=None)
        self.assertIsNone(result["inputs"]["expense_id"])
        self.assertEqual(result["inputs"]["branch_id"], 2)
        self.assertEqual(calls, 0)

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
