import unittest
from datetime import date, timedelta
from packages.domain.rules import ClaimEvidence, preview


class PreviewTests(unittest.TestCase):
    today = date(2026, 12, 8)

    def check(self, age=0, claimed=158000, extracted=158000, docs=frozenset({"bill"}), required=frozenset()):
        claim = ClaimEvidence(self.today - timedelta(days=age), claimed, extracted, frozenset(docs), frozenset(required))
        return preview(claim, self.today)

    def test_date_boundary(self):
        for age in (0, 45):
            self.assertEqual(self.check(age)["preview"], "checks_passed")
        for age in (-1, 46):
            self.assertEqual(self.check(age)["preview"], "needs_fix")

    def test_multiple_findings(self):
        result = self.check(claimed=185000, docs={"bill"}, required={"bill", "voucher", "expense_summary"})
        self.assertEqual(len(result["findings"]), 3)

    def test_no_attachment_marks_needs_fix(self):
        result = self.check(docs=frozenset())
        self.assertEqual(result["preview"], "needs_fix")

    def test_zero_amount(self):
        self.assertEqual(self.check(claimed=0, extracted=0)["preview"], "needs_fix")
