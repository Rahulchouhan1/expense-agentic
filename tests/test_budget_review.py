import unittest

from apps.api.policy_review import review_budget
from apps.mcp.schemas import ExpensePolicyResult


class BudgetReviewTests(unittest.TestCase):
    def test_budget_boundaries(self):
        for remaining, expected in [(None, "pending"), (0, "exception_required"),
                                    (9.99, "exception_required"), (10, "within_budget")]:
            with self.subTest(remaining=remaining):
                policy = ExpensePolicyResult(found=True, expense_name="Expense", remaining_amount=remaining)
                self.assertEqual(review_budget(policy, 1000).status, expected)
