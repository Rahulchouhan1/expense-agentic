"""PDF validation and embedded-text extraction using pypdf.

Called by: packages/documents/formats.py:validate_receipt() on every PDF upload.
"""
from typing import BinaryIO

from pypdf import PdfReader
from pypdf.errors import PdfReadError


def validate_receipt_pdf(source: BinaryIO) -> None:
    source.seek(0)

    if source.read(5) != b"%PDF-":
        raise ValueError("Upload a PDF receipt.")

    source.seek(0)

    try:
        reader = PdfReader(source, strict=True)

        if reader.is_encrypted:
            raise ValueError("Upload an unencrypted PDF receipt.")

        if len(reader.pages) == 0:
            raise ValueError("The PDF must contain at least one page.")
    except PdfReadError as exc:
        raise ValueError("The PDF could not be read.") from exc

def extract_pdf_pages(source: BinaryIO) -> list[str]:
    source.seek(0)
    reader = PdfReader(source, strict=True)

    return [(page.extract_text() or "").strip() for page in reader.pages]