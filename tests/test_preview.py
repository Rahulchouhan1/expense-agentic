import unittest
from datetime import date, timedelta
from packages.domain.rules import ClaimEvidence, REQUIRED_DOCUMENTS, preview


class PreviewTests(unittest.TestCase):
    today = date(2026, 12, 8)

    def check(self, age=0, claimed=158000, extracted=158000, docs=REQUIRED_DOCUMENTS):
        claim = ClaimEvidence(self.today - timedelta(days=age), claimed, extracted, frozenset(docs))
        return preview(claim, self.today)

    def test_date_boundary(self):
        for age in (0, 45):
            self.assertEqual(self.check(age)["preview"], "checks_passed")
        for age in (-1, 46):
            self.assertEqual(self.check(age)["preview"], "needs_fix")

    def test_multiple_findings(self):
        self.assertEqual(len(self.check(claimed=185000, docs={"voucher"})["findings"]), 3)

    def test_zero_amount(self):
        self.assertEqual(self.check(claimed=0, extracted=0)["preview"], "needs_fix")
