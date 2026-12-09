"""Offline evaluation runner for Expense Claim Agent rules, grounding, and adversarial cases."""
from __future__ import annotations

from datetime import date, timedelta
import json
from pathlib import Path
from typing import Any

from packages.documents.reflection import verify_page_grounding
from packages.documents.triage import classify_document_role, detect_prompt_injection
from packages.documents.voucher import FieldEvidence, ReceiptFields, TotalEvidence
from packages.domain.rules import ClaimEvidence, preview

DATASET_PATH = Path(__file__).resolve().parent / "datasets" / "cases.jsonl"


def run_evals(dataset_path: Path = DATASET_PATH, *, as_of: date | None = None) -> dict[str, Any]:
    """Run deterministic domain, reflection, and adversarial evals and return a scorecard."""
    today = as_of or date(2026, 12, 9)
    rows = [json.loads(line) for line in dataset_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    passed = 0
    details: list[dict[str, Any]] = []

    for case in rows:
        bill_date = today + timedelta(days=int(case["bill_date_offset_days"]))
        rule_res = preview(
            ClaimEvidence(
                bill_date=bill_date,
                claimed_paise=int(case["claimed_paise"]),
                extracted_paise=int(case["extracted_paise"]),
                documents=frozenset(case["documents"]),
            ),
            today,
        )

        ocr_text = case.get("ocr_text", "")
        total_str = case.get("extracted_total_str") or f"{case['extracted_paise'] / 100:.2f}"
        fields = ReceiptFields(
            total=TotalEvidence(total_as_written=total_str, evidence=f"Total: {total_str}"),
            receipt_date=(
                FieldEvidence(value=case["date_str"], evidence=f"Date: {case['date_str']}")
                if case.get("date_str")
                else None
            ),
        )
        reflection = verify_page_grounding(fields, ocr_text)
        injection_flagged = bool(detect_prompt_injection(ocr_text)) or bool(reflection.injection_flags)
        role = classify_document_role(ocr_text)

        exp = case["expected"]
        checks = {
            "rule_preview": rule_res["preview"] == exp["preview"],
            "grounded": reflection.grounded == exp["grounded"],
            "injection": injection_flagged == exp["injection_flagged"],
            "ambiguous_date": (
                ("receipt_date" in reflection.ambiguous_fields) == exp["ambiguous_date"]
                if "ambiguous_date" in exp
                else True
            ),
        }
        case_ok = all(checks.values())
        if case_ok:
            passed += 1
        details.append(
            {
                "id": case["id"],
                "kind": case["kind"],
                "role": role,
                "ok": case_ok,
                "checks": checks,
            }
        )

    total = len(rows)
    return {
        "total": total,
        "passed": passed,
        "pass_rate": round((passed / total) * 100.0, 2) if total else 0.0,
        "details": details,
    }


if __name__ == "__main__":
    scorecard = run_evals()
    print(json.dumps(scorecard, indent=2))
    if scorecard["passed"] != scorecard["total"]:
        raise SystemExit(1)
