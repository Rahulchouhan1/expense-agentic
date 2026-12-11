"""Independent OCR cross-check and bounded self-correction reflection loop.

Verifies LLM-extracted receipt fields against embedded PDF text or local Tesseract OCR
to catch hallucinations and ambiguous DD/MM vs MM/DD dates.
"""
from __future__ import annotations

from collections.abc import Callable
from io import BytesIO
import re
import shutil
import subprocess

from pypdf import PdfReader
from pydantic import BaseModel, Field

from packages.documents.triage import detect_prompt_injection
from packages.documents.voucher import ReceiptFields

_DATE_SLASH_OR_DASH = re.compile(r"^\s*(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})\s*$")


class ReflectionResult(BaseModel):
    """Verification outcome comparing extracted fields against independent OCR/text."""

    grounded: bool = True
    ungrounded_fields: list[str] = Field(default_factory=list)
    ambiguous_fields: list[str] = Field(default_factory=list)
    injection_flags: list[str] = Field(default_factory=list)
    retries_used: int = 0
    needs_human_clarification: bool = False
    notes: list[str] = Field(default_factory=list)


def _normalize_text(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def _normalize_numeric(value: str) -> str:
    return re.sub(r"[^0-9.]", "", value)


def is_ambiguous_date(raw_date: str) -> bool:
    """Return True when a numeric date (e.g. 03/04/2025) cannot distinguish DD/MM vs MM/DD."""
    match = _DATE_SLASH_OR_DASH.fullmatch(raw_date or "")
    if not match:
        return False
    first, second = int(match.group(1)), int(match.group(2))
    return 1 <= first <= 12 and 1 <= second <= 12 and first != second


def extract_independent_ocr_text(page_bytes: bytes, *, media_type: str) -> str:
    """Extract independent text using pypdf and, when available, local Tesseract OCR."""
    chunks: list[str] = []
    if media_type == "application/pdf":
        try:
            reader = PdfReader(BytesIO(page_bytes), strict=False)
            for page in reader.pages:
                text = (page.extract_text() or "").strip()
                if text:
                    chunks.append(text)
        except Exception:
            pass

    if not chunks and shutil.which("tesseract"):
        img_bytes = page_bytes
        if media_type == "application/pdf" and shutil.which("pdftoppm"):
            try:
                img_bytes = subprocess.run(
                    ["pdftoppm", "-singlefile", "-png", "-scale-to", "1800", "-"],
                    input=page_bytes,
                    capture_output=True,
                    check=True,
                    timeout=15,
                ).stdout
            except Exception:
                img_bytes = b""
        if img_bytes:
            try:
                proc = subprocess.run(
                    ["tesseract", "stdin", "stdout"],
                    input=img_bytes,
                    capture_output=True,
                    check=True,
                    timeout=20,
                )
                ocr_out = proc.stdout.decode("utf-8", errors="ignore").strip()
                if ocr_out:
                    chunks.append(ocr_out)
            except Exception:
                pass
    return "\n".join(chunks)


def verify_page_grounding(fields: ReceiptFields, reference_text: str) -> ReflectionResult:
    """Verify extracted fields against independent OCR/embedded text and detect ambiguity."""
    ungrounded: list[str] = []
    ambiguous: list[str] = []
    notes: list[str] = []

    ref_norm = _normalize_text(reference_text)
    ref_num = _normalize_numeric(reference_text)
    has_reference = bool(ref_norm)

    if fields.total is not None and has_reference:
        total_num = _normalize_numeric(fields.total.total_as_written)
        ev_norm = _normalize_text(fields.total.evidence)
        if total_num and total_num not in ref_num and ev_norm and ev_norm not in ref_norm:
            ungrounded.append("total")
            notes.append(f"Extracted total '{fields.total.total_as_written}' was not found in OCR text.")

    for key in ("vendor", "reference_number", "receipt_date"):
        field = getattr(fields, key)
        if field is None:
            continue
        if key == "receipt_date" and is_ambiguous_date(field.value):
            ambiguous.append("receipt_date")
            notes.append(f"Date '{field.value}' is ambiguous between DD/MM and MM/DD.")
        if has_reference:
            val_norm = _normalize_text(field.value)
            ev_norm = _normalize_text(field.evidence)
            if val_norm and val_norm not in ref_norm and ev_norm and ev_norm not in ref_norm:
                ungrounded.append(key)
                notes.append(f"Extracted {key} '{field.value}' was not found in OCR text.")

    evidence_blob = "\n".join(
        filter(
            None,
            [
                reference_text,
                fields.total.evidence if fields.total else "",
                *(
                    getattr(fields, k).evidence
                    for k in ("vendor", "receipt_date", "reference_number", "expense_description")
                    if getattr(fields, k) is not None
                ),
            ],
        )
    )
    injection_flags = detect_prompt_injection(evidence_blob)
    if injection_flags:
        notes.append(f"Suspected prompt injection in document: {', '.join(injection_flags)}.")

    return ReflectionResult(
        grounded=not ungrounded,
        ungrounded_fields=ungrounded,
        ambiguous_fields=ambiguous,
        injection_flags=injection_flags,
        needs_human_clarification=bool(ungrounded or ambiguous or injection_flags),
        notes=notes,
    )


def strip_ungrounded_fields(fields: ReceiptFields, ungrounded: list[str]) -> ReceiptFields:
    """Drop ungrounded extracted fields instead of letting hallucinated values reach rules."""
    if not ungrounded:
        return fields
    data = fields.model_dump()
    for name in ungrounded:
        if name in data:
            data[name] = None
    return ReceiptFields.model_validate(data)


def reflect_and_retry(
    page_bytes: bytes,
    initial: ReceiptFields,
    reference_text: str,
    retry_fn: Callable[[bytes, str], ReceiptFields] | None = None,
    *,
    max_retries: int = 2,
) -> tuple[ReceiptFields, ReflectionResult]:
    """Verify extraction against OCR text, retrying up to max_retries before dropping ungrounded fields."""
    current = initial
    reflection = verify_page_grounding(current, reference_text)
    retries = 0

    while retry_fn is not None and reflection.ungrounded_fields and retries < max_retries:
        retries += 1
        hint = "; ".join(reflection.notes) or "Re-read carefully and quote exact text."
        current = retry_fn(page_bytes, hint)
        reflection = verify_page_grounding(current, reference_text)

    if reflection.ungrounded_fields:
        current = strip_ungrounded_fields(current, reflection.ungrounded_fields)

    reflection.retries_used = retries
    return current, reflection
