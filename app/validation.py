"""Deterministic post-extraction checks.

The LLM is a noisy parser, not an accountant. These checks catch the mistakes that
matter on invoices: totals that do not add up, unparseable dates, missing fields,
low OCR confidence and fields the model itself was unsure about.
"""
from datetime import date, datetime

from app.config import get_settings
from app.schemas import ExtractedInvoice, ValidationCheck, ValidationReport

DATE_FORMATS = (
    "%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y",
    "%m/%d/%Y", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%Y%m%d",
)

CONFIDENCE_FIELDS = ("vendor_name", "invoice_date", "total", "line_items")


def parse_invoice_date(value: str | None) -> date | None:
    if not value:
        return None
    s = value.strip()
    if len(s) >= 10 and s[4] in "-/." and s[7] == s[4]:
        try:
            return date.fromisoformat(s[:10].replace("/", "-").replace(".", "-"))
        except ValueError:
            pass
    if "년" in s or "월" in s:
        cleaned = s.replace("년", "-").replace("월", "-").replace("일", "").replace(" ", "").strip("-")
    else:
        cleaned = s
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _close(a: float, b: float, tol: float) -> bool:
    return abs(a - b) <= tol + 1e-9


def validate_extraction(ext: ExtractedInvoice, ocr_confidence: float) -> ValidationReport:
    settings = get_settings()
    tol = settings.total_tolerance
    checks: list[ValidationCheck] = []
    flagged: list[str] = []

    def flag(field: str) -> None:
        if field not in flagged:
            flagged.append(field)

    def check(code: str, passed: bool, message: str, field: str | None = None) -> None:
        checks.append(ValidationCheck(code=code, passed=passed, message=message))
        if not passed and field:
            flag(field)

    # 1. Required fields
    for field, value in (("vendor_name", ext.vendor_name), ("invoice_date", ext.invoice_date), ("total", ext.total)):
        present = value is not None and (not isinstance(value, str) or bool(value.strip()))
        check(f"required_{field}", present, f"{field} is {'present' if present else 'missing'}", None if present else field)

    # 2. Date must parse
    parsed = parse_invoice_date(ext.invoice_date)
    check("date_parseable", parsed is not None, f"invoice_date={ext.invoice_date!r} parsed as {parsed.isoformat() if parsed else 'invalid'}", None if parsed else "invoice_date")

    # 3. Line items exist and their arithmetic is consistent
    check("line_items_present", len(ext.line_items) > 0, f"{len(ext.line_items)} line item(s) extracted", None if ext.line_items else "line_items")
    item_math_ok = True
    for i, item in enumerate(ext.line_items):
        if item.unit_price is not None and item.quantity > 0:
            expected = item.quantity * item.unit_price
            if not _close(expected, item.amount, tol):
                item_math_ok = False
                flag(f"line_items[{i}].amount")
                checks.append(ValidationCheck(code="line_item_math", passed=False, message=f"line {i}: {item.quantity} x {item.unit_price} = {expected:.2f}, extracted amount {item.amount:.2f}"))
    if item_math_ok:
        checks.append(ValidationCheck(code="line_item_math", passed=True, message="all line amounts equal quantity x unit price"))

    items_sum = round(sum(item.amount for item in ext.line_items), 2)

    # 4. Subtotal vs sum of items
    if ext.subtotal is not None and ext.line_items:
        ok = _close(items_sum, ext.subtotal, max(tol, 0.01 * len(ext.line_items)))
        check("subtotal_matches_items", ok, f"items sum {items_sum:.2f} vs subtotal {ext.subtotal:.2f}", None if ok else "subtotal")

    # 5. Total = subtotal (or items sum) + tax - discount
    if ext.total is not None:
        base = ext.subtotal if ext.subtotal is not None else (items_sum if ext.line_items else None)
        if base is None:
            check("total_adds_up", False, "cannot verify total: no subtotal or line items", "total")
        else:
            expected_total = round(base + (ext.tax or 0.0) - (ext.discount or 0.0), 2)
            ok = _close(expected_total, ext.total, tol)
            check("total_adds_up", ok, f"expected total {expected_total:.2f}, extracted {ext.total:.2f}", None if ok else "total")

    # 6. OCR confidence gate
    ocr_ok = ocr_confidence >= settings.ocr_min_confidence
    check("ocr_confidence", ocr_ok, f"mean OCR confidence {ocr_confidence:.1f} (min {settings.ocr_min_confidence:.1f})", None if ocr_ok else "ocr")

    # 7. Model's own field confidences
    for field in CONFIDENCE_FIELDS:
        conf = ext.field_confidence.get(field)
        if conf is None:
            continue
        ok = conf >= settings.field_confidence_threshold
        check(f"field_confidence_{field}", ok, f"{field} confidence {conf:.2f} (min {settings.field_confidence_threshold:.2f})", None if ok else field)

    return ValidationReport(checks=checks, flagged_fields=flagged, needs_review=bool(flagged))


def apply_checks_to_extraction(ext: ExtractedInvoice, ocr_confidence: float) -> tuple[ValidationReport, ExtractedInvoice]:
    """Validate and normalize invoice_date to ISO when parseable (without mutating other fields)."""
    report = validate_extraction(ext, ocr_confidence)
    parsed = parse_invoice_date(ext.invoice_date)
    if parsed and ext.invoice_date != parsed.isoformat():
        ext = ext.model_copy(update={"invoice_date": parsed.isoformat()})
    return report, ext
