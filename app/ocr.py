"""OCR pipeline: image preprocessing + Tesseract (text and word-level confidence).

Receipt photos are noisy, unevenly lit and often low resolution, which makes stock
Tesseract output unusable. We convert to grayscale, stretch contrast, upscale small
images and apply a fast adaptive threshold (compare each pixel to a blurred background)
before OCR. That simple preprocessing produced far more usable receipt text than raw
Tesseract in our CORD benchmark.
"""
from dataclasses import dataclass
from io import BytesIO

import numpy as np
import pypdfium2 as pdfium
import pytesseract
from PIL import Image, ImageFilter, ImageOps

from app.config import get_settings


class OCRUnavailableError(RuntimeError):
    pass


@dataclass
class OCRResult:
    text: str
    mean_confidence: float  # 0-100
    word_count: int
    pages: int
    low_confidence_words: int


def _configure_tesseract() -> None:
    import os

    settings = get_settings()
    if settings.tesseract_cmd:
        pytesseract.pytesseract.tesseract_cmd = settings.tesseract_cmd
    # Use the environment variable instead of --tessdata-dir so paths containing spaces work.
    if settings.tessdata_prefix:
        os.environ["TESSDATA_PREFIX"] = settings.tessdata_prefix


def _tesseract_config(psm: int = 6) -> str:
    return f"--oem 1 --psm {psm}"


def preprocess_image(image: Image.Image) -> Image.Image:
    """Grayscale + autocontrast + upscale + adaptive threshold."""
    img = ImageOps.exif_transpose(image).convert("L")
    img = ImageOps.autocontrast(img)
    if img.width < 1200:
        scale = 1400 / max(img.width, 1)
        img = img.resize((int(img.width * scale), int(img.height * scale)), Image.LANCZOS)
    arr = np.asarray(img, dtype=np.float32)
    # Background estimate by subtracting a padded, heavily blurred copy avoids edge artifacts.
    padded = np.pad(arr, ((24, 24), (24, 24)), mode="edge")
    background = np.asarray(
        Image.fromarray(padded.astype("uint8")).filter(ImageFilter.GaussianBlur(radius=18)), dtype=np.float32
    )[24:-24, 24:-24]
    mask = arr > (background * 0.92)
    return Image.fromarray((mask * 255).astype("uint8"))


def _ocr_pil(img: Image.Image, lang: str, psm: int = 6) -> OCRResult:
    _configure_tesseract()
    config = _tesseract_config(psm)
    try:
        data = pytesseract.image_to_data(img, lang=lang, config=config, output_type=pytesseract.Output.DICT)
    except pytesseract.TesseractNotFoundError as exc:
        raise OCRUnavailableError("Tesseract binary not found. Install Tesseract or set TESSERACT_CMD.") from exc

    lines: dict[tuple[int, int, int, int], list[str]] = {}
    confidences: list[float] = []
    low_conf = 0
    n = len(data.get("text", []))
    for i in range(n):
        text = (data["text"][i] or "").strip()
        if not text:
            continue
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            conf = -1.0
        key = (data["page_num"][i], data["block_num"][i], data["par_num"][i], data["line_num"][i])
        lines.setdefault(key, []).append(text)
        if conf >= 0:
            confidences.append(conf)
            if conf < 50:
                low_conf += 1

    text = "\n".join(" ".join(words) for _, words in sorted(lines.items()))
    mean_conf = round(sum(confidences) / len(confidences), 2) if confidences else 0.0
    return OCRResult(text=text.strip(), mean_confidence=mean_conf, word_count=len(confidences), pages=1, low_confidence_words=low_conf)


def ocr_image_bytes(data: bytes) -> OCRResult:
    settings = get_settings()
    try:
        with Image.open(BytesIO(data)) as image:
            prepared = preprocess_image(image)
    except Exception as exc:
        raise ValueError(f"Unreadable image: {exc}") from exc
    return _ocr_pil(prepared, settings.ocr_lang, psm=6)


def pdf_to_images(data: bytes, max_pages: int) -> list[Image.Image]:
    doc = pdfium.PdfDocument(data)
    try:
        images = []
        for i in range(min(len(doc), max_pages)):
            page = doc[i]
            bitmap = page.render(scale=2.2)
            images.append(bitmap.to_pil())
        return images
    finally:
        doc.close()


def ocr_document(data: bytes, content_type: str | None = None, filename: str | None = None) -> OCRResult:
    """OCR a PDF (first N pages) or an image. Uses content sniffing, not the client's MIME type."""
    settings = get_settings()
    is_pdf = data[:5] == b"%PDF-" or (filename or "").lower().endswith(".pdf")
    if is_pdf:
        try:
            images = pdf_to_images(data, settings.ocr_max_pdf_pages)
        except Exception as exc:
            raise ValueError(f"Unreadable PDF: {exc}") from exc
        if not images:
            raise ValueError("PDF has no pages")
        results = [_ocr_pil(preprocess_image(img), settings.ocr_lang, psm=6) for img in images]
        total_words = sum(r.word_count for r in results)
        weighted = sum(r.mean_confidence * r.word_count for r in results) / total_words if total_words else 0.0
        text = "\n\n".join(f"--- Page {i + 1} ---\n{r.text}" for i, r in enumerate(results) if r.text)
        return OCRResult(
            text=text.strip(),
            mean_confidence=round(weighted, 2),
            word_count=total_words,
            pages=len(results),
            low_confidence_words=sum(r.low_confidence_words for r in results),
        )
    return ocr_image_bytes(data)
