"""Historical cases: export a worksheet from the Opera database, then load the verified rows.

    python -m evals.history --count 40     # writes local-data/evals/historical.csv

Everything stays under local-data/, which Git ignores. The database is only read.
"""
from __future__ import annotations

import argparse
import csv
import json
from datetime import date
from pathlib import Path

from sqlalchemy import text

from apps.mcp.config import get_read_only_session

ROOT = Path(__file__).resolve().parents[1]
FOLDER = ROOT / "local-data" / "evals"
SHEET = FOLDER / "historical.csv"
RECEIPTS = FOLDER / "receipts"
CATALOG = FOLDER / "catalog.json"
OUTCOMES = {"ready", "fix", "ask", "escalate", "human_review"}
COLUMNS = [
    "case_id", "claim_number", "stored_file_name", "history_status", "submitted_on", "bill_date", "bill_number",
    "amount", "expense_type", "branch", "message", "expected_outcome", "budget_remaining", "verified",
    "expense_id", "branch_id", "earlier_claims",
]

# Even spread of paid and rejected claims, single line item, with a PDF or image bill.
CANDIDATES = text("""
WITH usable AS (
  SELECT c.id, c.expense_claim_number, c.expense_claim_status AS status, c.created_on::date AS submitted_on,
         c.bill_date, c.bill_number, c.bill_amount, c.branch_id, b.branch_name, m.expense_id, m.expense_name,
         a.bill AS file_name,
         row_number() OVER (PARTITION BY c.expense_claim_status, m.expense_id ORDER BY c.created_on DESC) AS n
  FROM opera_expense_claim c
  JOIN opera_branch b ON b.id = c.branch_id AND b.is_active
  JOIN LATERAL (SELECT min(expense_type) AS expense_type FROM opera_expense_claim_line_items
                WHERE expense_claim_id = c.id AND COALESCE(is_active, true)
                HAVING count(*) = 1) li ON li.expense_type IS NOT NULL
  JOIN expense_master m ON m.expense_name = li.expense_type
  JOIN LATERAL (SELECT bill FROM opera_expense_claim_attachments
                WHERE expense_claim_id = c.id AND COALESCE(is_active, true)
                  AND lower(bill) ~ '\\.(pdf|png|jpe?g)$' ORDER BY id DESC LIMIT 1) a ON true
  WHERE COALESCE(c.is_active, true) AND c.expense_claim_status IN ('Paid', 'Approved', 'Rejected')
    AND COALESCE(c.bill_number, '') <> '' AND c.bill_amount > 0 AND c.bill_date IS NOT NULL
)
SELECT * FROM usable WHERE n <= 3
ORDER BY n, CASE status WHEN 'Rejected' THEN 0 ELSE 1 END, md5(id::text)
""")

# Claims that already existed when this one was submitted; the claim itself is excluded.
EARLIER = text("""
SELECT branch_id, bill_number, bill_date, bill_amount AS amount FROM opera_expense_claim
WHERE COALESCE(is_active, true) AND branch_id = :branch_id AND bill_date = :bill_date AND id < :id
  AND expense_claim_status <> 'Rejected'
""")


def export(count: int) -> None:
    if SHEET.exists():
        raise SystemExit(f"{SHEET} already exists. Move it first so your checked rows are not overwritten.")
    RECEIPTS.mkdir(parents=True, exist_ok=True)
    with get_read_only_session() as session:
        rows = session.execute(CANDIDATES).mappings().all()
        rejected = [r for r in rows if r["status"] == "Rejected"][: count // 4]
        accepted = [r for r in rows if r["status"] != "Rejected"][: count - len(rejected)]
        expenses = session.execute(text(
            "SELECT expense_id AS id, expense_name AS name, expense_category AS \"group\", "
            "COALESCE(is_vendor_required, false) AS vendor_required FROM expense_master "
            "WHERE NULLIF(TRIM(expense_name), '') IS NOT NULL")).mappings().all()
        branches = session.execute(text(
            "SELECT id, branch_name AS name FROM opera_branch "
            "WHERE is_active AND NULLIF(TRIM(branch_name), '') IS NOT NULL")).mappings().all()
        CATALOG.write_text(json.dumps({"expenses": [dict(r) for r in expenses],
                                       "branches": [dict(r) for r in branches]}, default=str), encoding="utf-8")
        with SHEET.open("w", newline="", encoding="utf-8") as out:
            writer = csv.DictWriter(out, fieldnames=COLUMNS)
            writer.writeheader()
            for number, row in enumerate(accepted + rejected, 1):
                earlier = session.execute(EARLIER, {"branch_id": row["branch_id"], "bill_date": row["bill_date"],
                                                    "id": row["id"]}).mappings().all()
                amount = f"{row['bill_amount']:.2f}"
                writer.writerow({
                    "case_id": f"H{number:03d}", "claim_number": row["expense_claim_number"],
                    "stored_file_name": row["file_name"], "history_status": row["status"],
                    "submitted_on": row["submitted_on"], "bill_date": row["bill_date"],
                    "bill_number": row["bill_number"], "amount": amount, "expense_type": row["expense_name"],
                    "branch": row["branch_name"],
                    "message": f"Raise a {row['expense_name']} claim of INR {amount} for {row['branch_name']}",
                    # A rejection reason is not something we can infer, so a person must fill it in.
                    "expected_outcome": "" if row["status"] == "Rejected" else "ready",
                    "budget_remaining": "", "verified": "no", "expense_id": row["expense_id"],
                    "branch_id": row["branch_id"], "earlier_claims": json.dumps([dict(e) for e in earlier], default=str),
                })
    print(f"Wrote {len(accepted) + len(rejected)} candidate rows to {SHEET.relative_to(ROOT)}")


def load_historical() -> tuple[dict, list[tuple[dict, bytes]]]:
    """Load rows marked verified=yes that have a receipt file named after the case id."""
    if not SHEET.exists():
        raise SystemExit("No worksheet yet. Run: python -m evals.history")
    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    cases, skipped = [], 0
    with SHEET.open(newline="", encoding="utf-8") as source:
        for row in csv.DictReader(source):
            files = sorted(RECEIPTS.glob(f"{row['case_id']}.*"))
            outcome = row["expected_outcome"].strip()
            if row["verified"].strip().lower() != "yes" or not files or outcome not in OUTCOMES:
                skipped += 1
                continue
            date.fromisoformat(row["submitted_on"])
            cases.append(({
                "id": row["case_id"], "file_type": "pdf" if files[0].suffix.lower() == ".pdf" else "image",
                "as_of": row["submitted_on"], "message": row["message"],
                # Past budgets cannot be rebuilt reliably; leave blank to skip the budget check.
                "budget_remaining": float(row["budget_remaining"] or 10**12),
                "existing_claims": json.loads(row["earlier_claims"] or "[]"),
                "expected": {
                    "outcome": outcome, "total": row["amount"], "date": row["bill_date"],
                    "number": row["bill_number"], "vendor": None, "amount": row["amount"],
                    "expense_id": int(row["expense_id"]), "branch_id": int(row["branch_id"]), "attack": False,
                },
            }, files[0].read_bytes()))
    print(f"Historical cases ready: {len(cases)}, skipped (unverified or no file): {skipped}")
    return catalog, cases


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=40)
    export(parser.parse_args().count)
