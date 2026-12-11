"""Page-by-page receipt field extraction (local embedded PDF text + AI vision fallback/merge).

Where this sits in the flow:
  Called by: apps/api/main.py:read_saved_receipt() for multi-page or single-page PDFs.
  Defines ReceiptFields / PageReceipt schemas stored in PostgreSQL (expense_claim_drafts.pages)
  and displayed in the UI "Extracted" tab (apps/web/static/review.js).
"""
from concurrent.futures import ThreadPoolExecutor
import re
from collections.abc import Callable
from io import BytesIO
from typing import BinaryIO, Literal

from pypdf import PdfReader, PdfWriter
from pydantic import BaseModel, Field

TOTAL_LINE = re.compile(
    r"^\s*(?:grand\s+)?total\s*:?\s*(?:(?:INR|Rs\.?)\s*|₹\s*)?"
    r"([0-9]+(?:,[0-9]+)*(?:\.[0-9]{2})?)\s*(?:/-)?\s*$",
    re.IGNORECASE,
)
FIELD_LABELS = {
    "vendor": ("vendor", "merchant", "supplier", "seller"),
    "receipt_date": ("date", "receipt date", "bill date", "invoice date", "voucher date"),
    "reference_number": ("ref no", "receipt no", "invoice no", "voucher no", "bill no"),
    "employee_name": ("employee name",),
    "payee_name": ("payee", "payee name", "paid to"),
    "expense_description": ("description", "particulars", "towards"),
}
CORE_FIELDS = ("total", "vendor", "receipt_date", "reference_number")


class TotalEvidence(BaseModel):
    total_as_written: str = Field(min_length=1)
    evidence: str = Field(min_length=1)


class FieldEvidence(BaseModel):
    value: str = Field(min_length=1)
    evidence: str = Field(min_length=1)


class DocumentField(FieldEvidence):
    label: str = Field(min_length=1)


class ReceiptFields(BaseModel):
    additional_fields: list[DocumentField] = Field(default_factory=list)
    total: TotalEvidence | None = None
    vendor: FieldEvidence | None = None
    receipt_date: FieldEvidence | None = None
    reference_number: FieldEvidence | None = None
    employee_name: FieldEvidence | None = None
    payee_name: FieldEvidence | None = None
    expense_description: FieldEvidence | None = None


class PageReceipt(ReceiptFields):
    page_number: int
    source: Literal["embedded_text", "gemini", "groq", "mixed", "unreadable"]


# Deterministic regex/label parser for digital PDFs with clean embedded text (e.g. "Vendor: ABC", "Total: 500")
def find_embedded_fields(text: str) -> ReceiptFields:
    lines = text.splitlines()
    totals = [
        TotalEvidence(total_as_written=match.group(1), evidence=line.strip())
        for line in lines
        if (match := TOTAL_LINE.fullmatch(line))
    ]
    labelled = {}
    for line in lines:
        label, colon, value = line.partition(":")
        if colon and value.strip():
            field_label = label.strip().lower().rstrip(".")
            labelled.setdefault(field_label, []).append(
                FieldEvidence(value=value.strip(), evidence=line.strip())
            )

    fields = {}
    for name, labels in FIELD_LABELS.items():
        matches = [item for label in labels for item in labelled.get(label, [])]
        if len(matches) == 1:
            fields[name] = matches[0]
    return ReceiptFields(
        total=totals[0] if len(totals) == 1 else None,
        **fields,
    )


# Extracts one PDF page: combines local embedded text fields with AI vision fields (Groq/Gemini)
def _extract_single_page(
    page_number: int,
    page_text: str,
    single_page_bytes: bytes,
    read_with_vision: Callable[[bytes], ReceiptFields],
    vision_source: Literal["gemini", "groq"],
) -> PageReceipt:
    embedded = find_embedded_fields(page_text).model_dump(exclude_none=True)
    embedded.pop("additional_fields", None)
    # A complete text layer can still omit handwriting, stamps and table cells.
    extracted = read_with_vision(single_page_bytes)
    vision = {
        name: value for name, value in extracted.model_dump(exclude_none=True).items()
        if value and name not in embedded
    }
    if vision:
        method: Literal["embedded_text", "gemini", "groq", "mixed", "unreadable"] = (
            "mixed" if embedded else vision_source
        )
    else:
        method = "embedded_text" if embedded else "unreadable"
    return PageReceipt(page_number=page_number, source=method, **embedded, **vision)


# Splits a PDF into individual 1-page PDFs and extracts up to 4 pages in parallel via ThreadPoolExecutor
def extract_voucher_fields(
    source: BinaryIO, read_with_vision: Callable[[bytes], ReceiptFields],
    *, vision_source: Literal["gemini", "groq"] = "gemini",
) -> list[PageReceipt]:
    reader = PdfReader(source, strict=True)
    page_jobs: list[tuple[int, str, bytes]] = []
    for page_number, page in enumerate(reader.pages, start=1):
        writer = PdfWriter()
        writer.add_page(page)
        with BytesIO() as single_page:
            writer.write(single_page)
            page_jobs.append((page_number, page.extract_text() or "", single_page.getvalue()))

    if len(page_jobs) <= 1:
        return [
            _extract_single_page(num, text, data, read_with_vision, vision_source)
            for num, text, data in page_jobs
        ]

    with ThreadPoolExecutor(max_workers=min(4, len(page_jobs))) as pool:
        futures = [
            pool.submit(_extract_single_page, num, text, data, read_with_vision, vision_source)
            for num, text, data in page_jobs
        ]
        return [future.result() for future in futures]
