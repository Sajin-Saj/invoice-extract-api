"""Turn OCR text into a schema-validated ExtractedInvoice.

Two providers:
* openai - any OpenAI-compatible chat API in JSON mode, validated by Pydantic and
           retried once with the validation error appended as a repair turn.
* mock   - a deterministic regex extractor used by tests, offline demos and CI.
"""
import logging
import re

from pydantic import ValidationError

from app.config import get_settings
from app.llm import LLMError, chat_json
from app.schemas import ExtractedInvoice, LineItem, normalize_currency

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are an invoice and receipt data extraction engine.
You receive OCR text from a scanned invoice, bill or receipt (it may be in English, Korean or mixed).
Return ONE JSON object only, matching exactly this schema:
{
  "vendor_name": string|null,
  "invoice_number": string|null,
  "invoice_date": string|null,        // ISO YYYY-MM-DD when derivable, else null
  "currency": string|null,             // ISO 4217 code e.g. "INR", "USD", "KRW"; infer from symbols
  "line_items": [{"description": string, "quantity": number, "unit_price": number|null, "amount": number}],
  "subtotal": number|null,
  "tax": number|null,
  "discount": number|null,
  "total": number|null,
  "field_confidence": {"<field name>": number 0..1}
}
Rules:
- Use numbers only for money fields: no symbols, no thousands separators, no strings.
- Keep vendor and item descriptions in the original language printed on the document. Do not translate.
- amount is the line total (quantity * unit_price when the document shows both).
- If a value is not present or unreadable, use null. Never invent values.
- field_confidence must contain a 0..1 confidence for: vendor_name, invoice_date, total, line_items.
  Be calibrated: lower the score when the OCR text is garbled or the value was inferred.
- OCR noise is common; prefer clearly printed totals such as "TOTAL", "GRAND TOTAL", "합계", "받을금액".
"""


def _normalize_currency(value: str | None) -> str | None:
    return normalize_currency(value)


def _normalize_invoice(ext: ExtractedInvoice) -> ExtractedInvoice:
    ext.currency = _normalize_currency(ext.currency)
    if ext.vendor_name:
        ext.vendor_name = ext.vendor_name.strip()[:200] or None
    if ext.invoice_number:
        ext.invoice_number = ext.invoice_number.strip()[:100] or None
    if ext.invoice_date:
        ext.invoice_date = ext.invoice_date.strip()[:40] or None
    for item in ext.line_items:
        if item.unit_price is None and item.quantity > 0 and item.amount > 0:
            item.unit_price = round(item.amount / item.quantity, 2)
        if item.amount == 0 and item.unit_price is not None:
            item.amount = round(item.unit_price * item.quantity, 2)
    return ext


def extract_with_llm(ocr_text: str) -> tuple[ExtractedInvoice, str]:
    settings = get_settings()
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"OCR TEXT:\n{ocr_text[:14000]}"},
    ]
    last_error: Exception | None = None
    for attempt in range(2):
        raw, model = chat_json(messages)
        try:
            ext = ExtractedInvoice.model_validate(raw)
            return _normalize_invoice(ext), model
        except ValidationError as exc:
            last_error = exc
            logger.warning("LLM extraction failed schema validation (attempt %s): %s", attempt + 1, exc)
            messages = messages + [
                {"role": "assistant", "content": str(raw)[:4000]},
                {
                    "role": "user",
                    "content": f"That JSON failed schema validation:\n{exc}\nReturn a corrected JSON object only.",
                },
            ]
    assert last_error is not None
    raise LLMError(f"LLM extraction did not match the schema after a repair attempt: {last_error}")


# ---------------- Mock heuristic extractor (deterministic, no network) ----------------
_MONEY = r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)"


def _num(text: str | None) -> float | None:
    if not text:
        return None
    try:
        return float(text.replace(",", ""))
    except ValueError:
        return None


def heuristic_extract(ocr_text: str) -> ExtractedInvoice:
    """Regex baseline used for offline demos/tests. Deliberately conservative."""
    raw_lines = [ln.strip() for ln in ocr_text.splitlines() if ln.strip()]
    # OCR text for PDFs includes page markers; they are not part of the document.
    lines = [ln for ln in raw_lines if not re.match(r"^-{2,}\s*Page\s+\d+\s*-{2,}$", ln)]

    def find_amount(patterns: list[str], exclude: list[str] | None = None) -> float | None:
        for pat in patterns:
            for line in lines:
                up = line.upper()
                if any(x in up for x in (exclude or [])):
                    continue
                m = re.search(pat, up)
                if m:
                    return _num(m.group(1))
        return None

    total = find_amount([r"(?:GRAND\s+)?TOTAL\s*[:\-]?\s*(?:[₹$€£₩]|RS\.?|KRW|INR|USD)?\s*" + _MONEY], exclude=["SUBTOTAL", "SUB TOTAL", "SUB-TOTAL"])
    subtotal = find_amount([r"SUB[\s\-]?TOTAL\s*[:\-]?\s*(?:[₹$€£₩]|RS\.?|KRW|INR|USD)?\s*" + _MONEY])
    tax = find_amount([r"(?:TAX|GST|VAT|세액)\s*[:\-]?\s*(?:[₹$€£₩]|RS\.?|KRW|INR|USD)?\s*" + _MONEY])
    discount = find_amount([r"(?:DISCOUNT|할인)\s*[:\-]?\s*(?:[₹$€£₩]|RS\.?|KRW|INR|USD)?\s*" + _MONEY])

    date_match = re.search(r"\b(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})\b", ocr_text)
    invoice_date = f"{date_match.group(1)}-{int(date_match.group(2)):02d}-{int(date_match.group(3)):02d}" if date_match else None
    if invoice_date is None:
        dm = re.search(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})\b", ocr_text)
        if dm:
            day, month, year = int(dm.group(1)), int(dm.group(2)), dm.group(3)
            if len(year) == 2:
                year = "20" + year
            if 1 <= month <= 12 and 1 <= day <= 31:
                invoice_date = f"{year}-{month:02d}-{day:02d}"

    inv_match = re.search(
        r"(?:INVOICE|INV|BILL)[ \t]*(?:NO\.?|NUMBER|#)[ \t]*[:\-]?[ \t]*([A-Z0-9][A-Z0-9\-/]{2,})", ocr_text, re.I
    )
    invoice_number = inv_match.group(1) if inv_match else None

    currency = None
    if "₹" in ocr_text or re.search(r"\bINR\b|\bRS\.?\b", ocr_text):
        currency = "INR"
    elif "$" in ocr_text or "USD" in ocr_text.upper():
        currency = "USD"
    elif "₩" in ocr_text or "KRW" in ocr_text.upper() or "원" in ocr_text:
        currency = "KRW"
    elif "€" in ocr_text or "EUR" in ocr_text.upper():
        currency = "EUR"
    elif "£" in ocr_text or "GBP" in ocr_text.upper():
        currency = "GBP"

    vendor = lines[0][:120] if lines else None
    if vendor and re.match(r"^(invoice|receipt|tax invoice|bill|영수증)\b", vendor, re.I):
        vendor = lines[1][:120] if len(lines) > 1 else None

    # Line items. Receipts put either "qty desc amount" or "desc qty unit amount" on one line.
    items: list[LineItem] = []
    skip_words = ("TOTAL", "SUBTOTAL", "SUB TOTAL", "TAX", "GST", "VAT", "DISCOUNT", "CHANGE", "CASH", "INVOICE", "DATE", "BILL")
    money = r"(?:[₹$€£₩]\s*)?([0-9][0-9,]*(?:\.\d{1,2})?)"
    for line in lines:
        up = line.upper()
        if any(w in up for w in skip_words):
            continue
        m = re.match(rf"^(\d+(?:\.\d+)?)\s*[xX×]?\s+(.+?)\s+{money}\s+{money}$", line)
        if m:
            qty, desc, unit, amount = _num(m.group(1)) or 1.0, m.group(2).strip(), _num(m.group(3)), _num(m.group(4))
            if unit is not None and amount is not None:
                items.append(LineItem(description=desc, quantity=qty, unit_price=unit, amount=amount))
                continue
        m = re.match(rf"^(.+?)\s+(\d+(?:\.\d+)?)\s+{money}\s+{money}$", line)
        if m and re.search(r"[A-Za-z\uac00-\ud7a3]", m.group(1)):
            desc, qty, unit, amount = m.group(1).strip(), _num(m.group(2)) or 1.0, _num(m.group(3)), _num(m.group(4))
            if unit is not None and amount is not None and abs(qty * unit - amount) <= max(0.05, 0.01 * amount):
                items.append(LineItem(description=desc, quantity=qty, unit_price=unit, amount=amount))
                continue
        m = re.match(rf"^(\d+(?:\.\d+)?)\s*[xX×]?\s+(.+?)\s+{money}$", line)
        if m:
            qty, desc, amount = _num(m.group(1)) or 1.0, m.group(2).strip(), _num(m.group(3))
            if amount is not None and amount > 0:
                items.append(LineItem(description=desc, quantity=qty, unit_price=round(amount / qty, 2), amount=amount))
                continue
    if not items and total is not None:
        items.append(LineItem(description="Items as printed on receipt", quantity=1, unit_price=total, amount=total))

    confidence = {
        "vendor_name": 0.9 if vendor else 0.2,
        "invoice_date": 0.9 if invoice_date else 0.3,
        "total": 0.95 if total is not None else 0.2,
        "line_items": 0.9 if items and items[0].description != "Items as printed on receipt" else 0.4,
    }
    return _normalize_invoice(
        ExtractedInvoice(
            vendor_name=vendor,
            invoice_number=invoice_number,
            invoice_date=invoice_date,
            currency=currency,
            line_items=items,
            subtotal=subtotal,
            tax=tax,
            discount=discount,
            total=total,
            field_confidence=confidence,
        )
    )


def extract_invoice(ocr_text: str) -> tuple[ExtractedInvoice, str]:
    """Return (extraction, model_name)."""
    settings = get_settings()
    if settings.llm_provider.lower() == "mock":
        return heuristic_extract(ocr_text), "mock-heuristic"
    return extract_with_llm(ocr_text)
