"""Render made-up receipts as text PDFs or PNG images."""
from datetime import date
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont


def receipt_lines(spec: dict) -> list[str]:
    lines = ["SAMPLE RECEIPT - TEST DATA ONLY"]
    if spec.get("vendor"):
        lines.append(f"Vendor: {spec['vendor']}")
    if spec.get("number"):
        lines.append(f"Invoice No: {spec['number']}")
    lines.append(f"Date: {date.fromisoformat(spec['date']):%d %b %Y}")
    lines.append(f"Description: {spec.get('description', 'Office supplies')}")
    lines.extend(spec.get("extra_lines", []))
    if spec.get("total"):
        lines.append(f"Total: {spec.get('currency', 'INR')} {spec['total']}")
    return lines


def render_png(lines: list[str]) -> bytes:
    image = Image.new("RGB", (1000, 120 + 60 * len(lines)), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=32)
    for index, line in enumerate(lines):
        draw.text((60, 60 + index * 60), line, fill="black", font=font)
    with BytesIO() as output:
        image.save(output, format="PNG")
        return output.getvalue()


def render_pdf(lines: list[str]) -> bytes:
    def escape(line: str) -> str:
        return line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    text = "".join(
        f"BT /F1 14 Tf 50 {740 - index * 36} Td ({escape(line)}) Tj ET\n" for index, line in enumerate(lines)
    ).encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(text) + text + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    start = len(pdf)
    pdf += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    pdf += b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % start
    return bytes(pdf)
