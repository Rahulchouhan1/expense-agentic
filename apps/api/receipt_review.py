"""Receipt amount parsing and reconciliation against the user's claimed amount.

Where this sits in the flow:
  Called by:
    - main.py:/receipts/{receipt_id}/review (manual mode)
    - claim_drafts.py:evaluate() (every time a draft is loaded or updated)
  Delegates numeric comparison to packages/domain/rules.py:amount_findings().
"""
import re
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints

from packages.documents.voucher import PageReceipt
from packages.domain.rules import amount_findings

# Matches Indian Rupee strings (e.g. "INR 1,850.00", "Rs. 500/-", "₹1850")
RECEIPT_AMOUNT = re.compile(
    r"^(?:INR\s*|Rs\.?\s*|₹\s*)?"
    r"([0-9]{1,10}|[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,2}(?:,[0-9]{2})*,[0-9]{3})"
    r"(?:\.([0-9]{1,2}))?\s*(?:/-)?$",
    re.IGNORECASE,
)
# Flags foreign currencies so non-INR receipts are sent for human review instead of auto-matching
FOREIGN_CURRENCY = re.compile(r"[$€£¥]|\b(?:USD|EUR|GBP|JPY|AED|CAD|AUD)\b", re.IGNORECASE)


class ClaimDetails(BaseModel):
    claimed_amount: Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2)]
    category: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)] | None = None
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] = ""


class AmountCheck(BaseModel):
    status: Literal["matches", "mismatch", "needs_review"]
    claimed_paise: int
    receipt_paise: int | None = None
    message: str


class ReceiptReview(BaseModel):
    claim: ClaimDetails
    pages: list[PageReceipt]
    amount_check: AmountCheck


# Parses each extracted page total into paise (1 INR = 100 paise) and compares with claimed_amount.
# Returns "matches", "mismatch", or "needs_review" (if unreadable, foreign currency, or conflicting page totals).
def review_receipt(pages: list[PageReceipt], claim: ClaimDetails) -> ReceiptReview:
    claimed_paise = int(claim.claimed_amount * 100)
    amounts = set()
    uncertain = False
    for page in pages:
        if page.total is None:
            continue
        match = RECEIPT_AMOUNT.fullmatch(page.total.total_as_written.strip())
        if match is None or FOREIGN_CURRENCY.search(page.total.evidence):
            uncertain = True
            continue
        rupees, fraction = match.groups()
        paise = int(rupees.replace(",", "")) * 100 + int((fraction or "").ljust(2, "0"))
        amounts.add(paise)

    if uncertain or len(amounts) != 1 or 0 in amounts:
        check = AmountCheck(
            status="needs_review",
            claimed_paise=claimed_paise,
            message="The receipt total is unclear. Check the original or upload a clearer INR receipt.",
        )
    else:
        receipt_paise = amounts.pop()
        findings = amount_findings(claimed_paise, receipt_paise)
        check = AmountCheck(
            status="mismatch" if findings else "matches",
            claimed_paise=claimed_paise,
            receipt_paise=receipt_paise,
            message=findings[0] if findings else "The claimed amount matches the extracted receipt total.",
        )
    return ReceiptReview(claim=claim, pages=pages, amount_check=check)
