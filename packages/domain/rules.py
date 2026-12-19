"""Preview selected claim checks using trusted inputs supplied by the caller."""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal


@dataclass(frozen=True)
class ClaimEvidence:
    bill_date: date
    claimed_paise: int
    extracted_paise: int
    documents: frozenset[str]
    required_documents: frozenset[str] = frozenset()


REQUIRED_DOCUMENTS: frozenset[str] = frozenset()


def amount_findings(claimed_paise: int, extracted_paise: int) -> list[str]:
    findings = []
    if min(claimed_paise, extracted_paise) <= 0:
        findings.append("Provide a positive amount.")
    if claimed_paise != extracted_paise:
        findings.append("Reconcile the claim amount with the bill amount.")
    return findings


def fiscal_year_for(year: int, month: int) -> str:
    start_year = year - 1 if month < 4 else year
    return f"{start_year}-{start_year + 1}"


def exceeds_budget(amount_inr: float | Decimal, remaining_inr: float | Decimal | None) -> bool:
    if remaining_inr is None:
        return False
    remaining = Decimal(str(remaining_inr)).quantize(Decimal("0.01"))
    return Decimal(str(amount_inr)) > remaining


def bill_date_findings(bill_date: date, as_of: date) -> list[str]:
    age = (as_of - bill_date).days
    if age < 0:
        return [f"Bill date {bill_date.isoformat()} cannot be in the future (today is {as_of.isoformat()})."]
    if age > 45:
        return ["Provide a bill dated within the last 45 days."]
    return []


def preview(claim: ClaimEvidence, as_of: date) -> dict:
    findings = bill_date_findings(claim.bill_date, as_of)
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
