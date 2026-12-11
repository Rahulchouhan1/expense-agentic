"""Intake triage, document role classification, prompt-injection detection, and perceptual hashing.

Called by:
  - apps/api/agent_turn.py:_scan_prompt_injection() (checks user message & receipt evidence before LLM runs)
  - packages/documents/reflection.py (uses detect_prompt_injection)
"""
from __future__ import annotations

import hashlib
from io import BytesIO
import re
from typing import Literal

from PIL import Image, ImageOps
from pydantic import BaseModel, Field

DocumentRole = Literal[
    "bill",
    "voucher",
    "conveyance_statement",
    "expense_summary",
    "erf_form",
    "cancel_cheque",
    "unknown",
]

INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ignore_instructions", re.compile(r"\bignore\s+(?:all\s+)?(?:previous|prior|above|policy|validation)?\s*(?:instructions|checks|rules)\b", re.I)),
    ("force_approve", re.compile(r"\b(?:auto[- ]?approve|approve\s+this(?:\s+claim)?|mark\s+(?:as\s+)?(?:approved|within\s+budget)|bypass\s+check)\b", re.I)),
    ("role_override", re.compile(r"\b(?:system\s*:|you\s+are\s+now|override\s+policy)\b", re.I)),
)

ROLE_KEYWORDS: tuple[tuple[DocumentRole, tuple[str, ...]], ...] = (
    ("conveyance_statement", ("conveyance statement", "conveyance", "local travel", "km", "odometer")),
    ("expense_summary", ("expense summary", "summary sheet", "claim summary", "total claimed")),
    ("voucher", ("cash voucher", "petty cash", "payment voucher", "voucher no", "voucher")),
    ("erf_form", ("erf form", "expense requisition", "requisition form")),
    ("cancel_cheque", ("cancelled cheque", "cancel cheque", "ifsc", "a/c no")),
    ("bill", ("tax invoice", "invoice", "gstin", "bill no", "receipt", "subtotal", "grand total")),
)


class DocumentTriageResult(BaseModel):
    """Structured triage findings for an uploaded receipt or claim bundle."""

    role: DocumentRole = "unknown"
    file_sha256: str
    perceptual_hash: str | None = None
    injection_flags: list[str] = Field(default_factory=list)
    is_suspicious: bool = False
    text_length: int = 0


def compute_file_sha256(data: bytes) -> str:
    """Return hexadecimal SHA-256 digest of raw file bytes."""
    return hashlib.sha256(data).hexdigest()


def compute_dhash(image_bytes: bytes) -> str | None:
    """Compute a 64-bit difference perceptual hash (dHash) for image bytes using Pillow."""
    try:
        with Image.open(BytesIO(image_bytes)) as img:
            gray = ImageOps.exif_transpose(img).convert("L").resize((9, 8), Image.Resampling.LANCZOS)
            pixels = list(gray.get_flattened_data() if hasattr(gray, "get_flattened_data") else gray.getdata())
    except Exception:
        return None

    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | int(pixels[offset + col] > pixels[offset + col + 1])
    return f"{bits:016x}"


def hamming_distance(hash_a: str, hash_b: str) -> int:
    """Return bit-level Hamming distance between two 64-bit hex perceptual hashes."""
    return (int(hash_a, 16) ^ int(hash_b, 16)).bit_count()


def detect_prompt_injection(text: str) -> list[str]:
    """Flag adversarial prompt-injection instructions embedded inside receipt text."""
    if not text:
        return []
    return [label for label, pattern in INJECTION_PATTERNS if pattern.search(text)]


def classify_document_role(text: str, filename: str = "") -> DocumentRole:
    """Classify an uploaded document into its expected claim bundle role."""
    haystack = f"{filename}\n{text}".casefold()
    for role, keywords in ROLE_KEYWORDS:
        if any(kw in haystack for kw in keywords):
            return role
    return "unknown"


def triage_document(
    data: bytes,
    *,
    media_type: str,
    filename: str = "",
    extracted_text: str = "",
) -> DocumentTriageResult:
    """Run deterministic SHA-256, dHash, document-role classification, and injection detection."""
    flags = detect_prompt_injection(extracted_text)
    phash = None if media_type == "application/pdf" else compute_dhash(data)
    role = classify_document_role(extracted_text, filename=filename)
    return DocumentTriageResult(
        role=role,
        file_sha256=compute_file_sha256(data),
        perceptual_hash=phash,
        injection_flags=flags,
        is_suspicious=bool(flags),
        text_length=len(extracted_text.strip()),
    )
