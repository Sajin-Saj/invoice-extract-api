"""Heuristic extraction, schema coercion, validation and date parsing unit tests."""
from datetime import date

import pytest

from app.extraction import heuristic_extract, _normalize_currency
from app.schemas import ExtractedInvoice, LineItem
from app.validation import apply_checks_to_extraction, parse_invoice_date, validate_extraction

CLEAN_TEXT = """ACME Supplies Pvt Ltd
INVOICE NO: INV-1001
Date: 2025-03-14
Description Qty Amount
2 Widget A 250.00 500.00
1 Service Fee 200.00 200.00
Subtotal 700.00
GST 126.00
TOTAL 826.00
"""


def test_heuristic_extraction_clean_invoice():
    ext = heuristic_extract(CLEAN_TEXT)
    assert ext.vendor_name == "ACME Supplies Pvt Ltd"
    assert ext.invoice_number == "INV-1001"
    assert ext.invoice_date == "2025-03-14"
    assert ext.subtotal == 700.0
    assert ext.tax == 126.0
    assert ext.total == 826.0
    assert len(ext.line_items) == 2
    assert ext.line_items[0].quantity == 2
    assert ext.line_items[0].unit_price == 250.0
    assert ext.line_items[0].amount == 500.0


def test_clean_invoice_passes_all_checks():
    ext = heuristic_extract(CLEAN_TEXT)
    report, normalized = apply_checks_to_extraction(ext, ocr_confidence=92.0)
    assert report.flagged_fields == []
    assert report.needs_review is False
    assert all(c.passed for c in report.checks)
    assert normalized.invoice_date == "2025-03-14"


def test_heuristic_infers_missing_unit_price_and_currency():
    text = """Solo Shop
Date: 14/03/2025
1 Coffee 120.00
TOTAL 120.00
"""
    ext = heuristic_extract(text.replace("TOTAL 120.00", "TOTAL ₹120.00"))
    assert ext.currency == "INR"
    assert ext.invoice_date == "2025-03-14"
    report, _ = apply_checks_to_extraction(ext, 90.0)
    # Without a subtotal, the total is verified against the sum of line items instead.
    assert "total" not in report.flagged_fields
    assert report.needs_review is False


def test_total_mismatch_is_flagged():
    ext = ExtractedInvoice(
        vendor_name="ACME",
        invoice_date="2025-03-14",
        currency="INR",
        line_items=[LineItem(description="Widget", quantity=2, unit_price=250, amount=500)],
        subtotal=500,
        tax=90,
        total=700,  # should be 590
        field_confidence={"vendor_name": 0.9, "invoice_date": 0.9, "total": 0.9, "line_items": 0.9},
    )
    report = validate_extraction(ext, 90.0)
    failed = {c.code for c in report.checks if not c.passed}
    assert "total_adds_up" in failed
    assert "total" in report.flagged_fields
    assert report.needs_review is True


def test_line_item_math_and_subtotal_are_flagged():
    ext = ExtractedInvoice(
        vendor_name="ACME",
        invoice_date="2025-03-14",
        line_items=[LineItem(description="Widget", quantity=3, unit_price=100, amount=350)],
        subtotal=350,
        total=350,
    )
    report = validate_extraction(ext, 90.0)
    failed = [c for c in report.checks if not c.passed]
    assert any(c.code == "line_item_math" for c in failed)
    assert "line_items[0].amount" in report.flagged_fields
    assert "total" not in report.flagged_fields  # 350 == items sum, even though item math is wrong


def test_missing_required_fields_and_low_ocr_are_flagged():
    ext = ExtractedInvoice(total=None, invoice_date=None, vendor_name=None, line_items=[])
    report = validate_extraction(ext, 20.0)
    flags = set(report.flagged_fields)
    assert {"vendor_name", "invoice_date", "total", "line_items", "ocr"} <= flags
    assert "subtotal" not in flags


def test_low_field_confidence_flags_specific_fields():
    ext = ExtractedInvoice(
        vendor_name="ACME",
        invoice_date="2025-03-14",
        line_items=[LineItem(description="x", quantity=1, unit_price=10, amount=10)],
        subtotal=10,
        total=10,
        field_confidence={"total": 0.4, "vendor_name": 0.95, "invoice_date": 0.9, "line_items": 0.8},
    )
    report = validate_extraction(ext, 95.0)
    assert report.flagged_fields == ["total"]
    assert any(c.code == "field_confidence_total" and not c.passed for c in report.checks)


def test_accepts_string_money_from_llm_and_normalizes_date():
    ext = ExtractedInvoice.model_validate(
        {
            "vendor_name": "  ACME  ",
            "invoice_date": "14/03/2025",
            "currency": "₹",
            "line_items": [{"description": "Widget", "quantity": "2", "unit_price": "₹250.00", "amount": "500"}],
            "subtotal": "500.00",
            "tax": "90",
            "total": "590.00",
            "field_confidence": {"total": "0.95", "vendor_name": 2},
        }
    )
    report, normalized = apply_checks_to_extraction(ext, 90.0)
    assert report.needs_review is False
    assert normalized.invoice_date == "2025-03-14"
    assert ext.currency == "INR"
    assert ext.line_items[0].unit_price == 250.0
    assert ext.field_confidence["vendor_name"] == 1.0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2025-03-14", date(2025, 3, 14)),
        ("14/03/2025", date(2025, 3, 14)),
        ("03/14/2025", date(2025, 3, 14)),
        ("14 Mar 2025", date(2025, 3, 14)),
        ("March 14, 2025", date(2025, 3, 14)),
        ("20250314", date(2025, 3, 14)),
        ("2025년 3월 14일", date(2025, 3, 14)),
        ("not a date", None),
        ("2025-13-40", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_invoice_date(raw, expected):
    assert parse_invoice_date(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("₹", "INR"), ("Rs.", "INR"), ("$", "USD"), ("usd", "USD"), ("₩", "KRW"), ("원", "KRW"), ("eur", "EUR"), ("", None), ("abc", None)],
)
def test_normalize_currency(raw, expected):
    assert _normalize_currency(raw) == expected
