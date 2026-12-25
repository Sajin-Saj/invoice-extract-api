"""OCR preprocessing and document tests (need Tesseract installed)."""
from io import BytesIO

import pytest
from PIL import Image, ImageDraw, ImageFont

from app.ocr import OCRResult, ocr_document, preprocess_image


def make_text_image(lines: list[str]) -> bytes:
    img = Image.new("RGB", (1000, 120 + 70 * len(lines)), "white")
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 44)
    except OSError:
        try:
            font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 44)
        except OSError:
            font = ImageFont.load_default(size=44)
    for i, line in enumerate(lines):
        draw.text((40, 40 + i * 70), line, fill="black", font=font)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_preprocess_returns_binary_grayscale_and_upscales():
    small = Image.new("RGB", (300, 150), "white")
    out = preprocess_image(small)
    assert out.mode == "L"
    assert out.width >= 1200
    assert set(out.getdata()).issubset({0, 255})


def test_ocr_document_reads_clean_image():
    data = make_text_image(["INVOICE", "TOTAL 1234.50", "Date 2025-03-14"])
    result = ocr_document(data, "image/png", "test.png")
    assert isinstance(result, OCRResult)
    assert result.pages == 1
    assert result.word_count >= 3
    txt = result.text.upper()
    assert "TOTAL" in txt
    assert "1234" in txt.replace(",", "").replace(" ", "")
    assert result.mean_confidence > 60


def test_ocr_unreadable_image_raises_value_error():
    with pytest.raises(ValueError):
        ocr_document(b"not an image", "image/png", "x.png")


def test_ocr_unreadable_pdf_raises_value_error():
    with pytest.raises(ValueError):
        ocr_document(b"%PDF-1.4 broken", "application/pdf", "x.pdf")
