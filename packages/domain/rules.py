"""Preview selected claim checks using trusted inputs supplied by the caller.

Pure deterministic business rules (NO database, NO LLM, NO network).
Called by:
  - apps/api/main.py:/claims/preview and routes/claims.py:/claims/preview
  - apps/api/receipt_review.py & policy_review.py (uses amount_findings)
  - apps/api/services/claim_service.py (uses validate_claim_creation before saving to Opera)
"""
from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class ClaimEvidence:
    bill_date: date
    claimed_paise: int
    extracted_paise: int
    documents: frozenset[str]
    required_documents: frozenset[str] = frozenset()


REQUIRED_DOCUMENTS: frozenset[str] = frozenset()


# Checks that claimed & extracted amounts are positive and match down to the last paisa
def amount_findings(claimed_paise: int, extracted_paise: int) -> list[str]:
    findings = []
    if min(claimed_paise, extracted_paise) <= 0:
        findings.append("Provide a positive amount.")
    if claimed_paise != extracted_paise:
        findings.append("Reconcile the claim amount with the bill amount.")
    return findings


# Enforces core rules: non-future bill date, <= 45 days old, amount match, and at least one attached doc
def preview(claim: ClaimEvidence, as_of: date) -> dict:
    findings = []
    age = (as_of - claim.bill_date).days
    if age < 0:
        findings.append(f"Bill date {claim.bill_date.isoformat()} cannot be in the future (today is {as_of.isoformat()}).")
    elif age > 45:
        findings.append("Provide a bill dated within the last 45 days.")
    findings.extend(amount_findings(claim.claimed_paise, claim.extracted_paise))
    if not claim.documents:
        findings.append("Attach at least one supporting bill or document.")
    for name in sorted(claim.required_documents - claim.documents):
        findings.append(f"Attach the {name.replace('_', ' ')}.")
    return {"preview": "needs_fix" if findings else "checks_passed", "findings": findings}


def to_paise(amount_inr: float) -> int:
    """Convert an INR amount to integer paise without float drift."""
    return round(amount_inr * 100)


def validate_claim_creation(
    *,
    bill_date: date,
    bill_amount_inr: float,
    line_item_amounts_inr: list[float],
    attached_documents: frozenset[str],
    as_of: date,
    required_documents: frozenset[str] = frozenset(),
) -> list[str]:
    """Run deterministic policy checks for expense claim creation."""
    bill_paise = to_paise(bill_amount_inr)
    line_sum_paise = sum(to_paise(item) for item in line_item_amounts_inr)
    result = preview(
        ClaimEvidence(
            bill_date=bill_date,
            claimed_paise=bill_paise,
            extracted_paise=line_sum_paise,
            documents=attached_documents,
            required_documents=required_documents,
        ),
        as_of,
    )
    findings = list(result["findings"])
    if not line_item_amounts_inr:
        findings.append("Provide at least one expense line item.")
    elif any(to_paise(item) <= 0 for item in line_item_amounts_inr):
        findings.append("Every line item amount must be positive.")
    return findings
