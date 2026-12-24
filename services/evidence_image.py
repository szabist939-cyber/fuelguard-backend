"""
Evidence photo processing: validation, compression and a burned-in watermark.

The watermark is drawn onto the pixels (not only stored as metadata), so a
downloaded or forwarded copy still carries the transaction id and capture
time. Images are downscaled and re-encoded as JPEG to keep storage small.
"""
from __future__ import annotations

from io import BytesIO

from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_DIMENSION = 1600
JPEG_QUALITY = 78


class InvalidEvidenceImage(ValueError):
    pass


def _font(size: int):
    for name in ("DejaVuSans-Bold.ttf", "arialbd.ttf", "Arial Bold.ttf", "DejaVuSans.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)  # Pillow ≥10.1 bundled scalable font
    except TypeError:
        return ImageFont.load_default()


def process_evidence_image(raw: bytes, watermark_lines: list[str]) -> tuple[bytes, dict]:
    """Returns (jpeg bytes, stats). Raises InvalidEvidenceImage on bad input."""
    if not raw:
        raise InvalidEvidenceImage("The uploaded file is empty")
    if len(raw) > MAX_UPLOAD_BYTES:
        raise InvalidEvidenceImage("Evidence photos must be 10 MB or smaller")
    try:
        img = Image.open(BytesIO(raw))
        img.load()
    except (UnidentifiedImageError, OSError) as exc:
        raise InvalidEvidenceImage("The uploaded file is not a readable image") from exc

    original_size = img.size
    img = ImageOps.exif_transpose(img).convert("RGB")
    img.thumbnail((MAX_DIMENSION, MAX_DIMENSION), Image.LANCZOS)

    # Semi-transparent strip along the bottom edge with the watermark text.
    width, height = img.size
    font_size = max(14, width // 45)
    font = _font(font_size)
    line_h = int(font_size * 1.35)
    pad = max(8, font_size // 2)
    strip_h = pad * 2 + line_h * len(watermark_lines)

    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    draw.rectangle([(0, height - strip_h), (width, height)], fill=(13, 27, 42, 170))
    y = height - strip_h + pad
    for line in watermark_lines:
        draw.text((pad, y), line, font=font, fill=(255, 255, 255, 235))
        y += line_h
    draw.text((width - pad, height - strip_h + pad), "FuelGuard", font=font,
              fill=(0, 180, 166, 235), anchor="ra")
    img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")

    out = BytesIO()
    img.save(out, format="JPEG", quality=JPEG_QUALITY, optimize=True, progressive=True)
    data = out.getvalue()
    return data, {
        "original_bytes": len(raw),
        "compressed_bytes": len(data),
        "original_dimensions": f"{original_size[0]}x{original_size[1]}",
        "stored_dimensions": f"{width}x{height}",
    }
