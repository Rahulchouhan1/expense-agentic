from typing import BinaryIO, Literal

from PIL import Image

from packages.documents.pdf import validate_receipt_pdf

ReceiptMediaType = Literal["application/pdf", "image/png", "image/jpeg"]
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
JPEG_SIGNATURE = b"\xff\xd8\xff"
MAX_IMAGE_PIXELS = 25_000_000


def detect_receipt_type(source: BinaryIO) -> ReceiptMediaType:
    source.seek(0)
    header = source.read(8)
    source.seek(0)
    if header.startswith(b"%PDF-"):
        return "application/pdf"
    if header == PNG_SIGNATURE:
        return "image/png"
    if header.startswith(JPEG_SIGNATURE):
        return "image/jpeg"
    raise ValueError("Upload a PDF, PNG, or JPEG receipt.")


def validate_receipt(source: BinaryIO) -> None:
    media_type = detect_receipt_type(source)
    if media_type == "application/pdf":
        validate_receipt_pdf(source)
        return

    image_format = "PNG" if media_type == "image/png" else "JPEG"
    try:
        with Image.open(source, formats=[image_format]) as image:
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise ValueError("The receipt image exceeds 25 megapixels.")
            if getattr(image, "is_animated", False):
                raise ValueError("Upload a still receipt image.")
            if image_format == "PNG":
                image.verify()
            else:
                image.load()
    except Image.DecompressionBombError as exc:
        raise ValueError("The receipt image exceeds 25 megapixels.") from exc
    except (OSError, SyntaxError, EOFError) as exc:
        raise ValueError(f"The {image_format} receipt could not be read.") from exc
