"""Pydantic request/response and extraction schemas."""
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


# ---------- Auth ----------
class RegisterRequest(BaseModel):
    email: str = Field(min_length=5, max_length=320, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    password: str = Field(min_length=8, max_length=128)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    email: str
    created_at: datetime


_CURRENCY_SYMBOLS = {
    "₹": "INR", "rs": "INR", "rs.": "INR", "inr": "INR", "rupee": "INR", "rupees": "INR",
    "$": "USD", "usd": "USD", "us$": "USD", "dollar": "USD",
    "€": "EUR", "eur": "EUR", "£": "GBP", "gbp": "GBP",
    "₩": "KRW", "원": "KRW", "krw": "KRW", "won": "KRW",
    "¥": "JPY", "jpy": "JPY", "円": "JPY",
}
_ISO_CURRENCIES = {
    "INR", "USD", "EUR", "GBP", "KRW", "JPY", "CNY", "AUD", "CAD", "SGD", "AED", "CHF", "NZD",
    "HKD", "MYR", "THB", "IDR", "PHP", "VND", "SEK", "NOK", "DKK", "PLN", "ZAR", "BRL", "MXN",
}


def normalize_currency(value: str | None) -> str | None:
    """Map symbols and common aliases to an ISO 4217 code; reject unknown strings."""
    if not value:
        return None
    key = value.strip().lower()
    if key in _CURRENCY_SYMBOLS:
        return _CURRENCY_SYMBOLS[key]
    upper = value.strip().upper()
    return upper if upper in _ISO_CURRENCIES else None


def _to_float(v: Any) -> Any:
    """Coerce LLM money strings like '$1,234.50' / '1.234,50' into floats."""
    if v is None or isinstance(v, (int, float)):
        return v
    if isinstance(v, str):
        s = v.strip()
        if not s or s.lower() in {"null", "none", "n/a", "-"}:
            return None
        s = "".join(ch for ch in s if ch.isdigit() or ch in ".-")
        if s.count(",") == 1 and s.count(".") == 0 and len(s.split(",")[-1]) == 2:
            s = s.replace(",", ".")
        else:
            s = s.replace(",", "")
        try:
            return float(s)
        except ValueError:
            return None
    return v


# ---------- Extraction (the LLM must return JSON matching ExtractedInvoice) ----------
class LineItem(BaseModel):
    description: str = Field(max_length=300)
    quantity: float = Field(ge=0, default=1)
    unit_price: float | None = Field(ge=0, default=None)
    amount: float = Field(ge=0, default=0)

    @field_validator("description", mode="before")
    @classmethod
    def _clean_description(cls, v: Any) -> str:
        return str(v or "").strip()[:300]

    @field_validator("quantity", "unit_price", "amount", mode="before")
    @classmethod
    def _coerce_money(cls, v: Any) -> Any:
        return _to_float(v)


class ExtractedInvoice(BaseModel):
    """Schema-constrained invoice/receipt extraction returned by the LLM."""

    vendor_name: str | None = None
    invoice_number: str | None = None
    invoice_date: str | None = None  # kept as string; parsed + checked by validation.py
    currency: str | None = None
    line_items: list[LineItem] = Field(default_factory=list)
    subtotal: float | None = None
    tax: float | None = None
    discount: float | None = None
    total: float | None = None
    field_confidence: dict[str, float] = Field(default_factory=dict)

    @field_validator("subtotal", "tax", "discount", "total", mode="before")
    @classmethod
    def _coerce_money(cls, v: Any) -> Any:
        return _to_float(v)

    @field_validator("currency", mode="before")
    @classmethod
    def _clean_currency(cls, v: Any) -> str | None:
        return normalize_currency(str(v)) if v is not None else None

    @field_validator("invoice_date", mode="before")
    @classmethod
    def _clean_date(cls, v: Any) -> str | None:
        if v is None:
            return None
        s = str(v).strip()
        return s or None

    @field_validator("field_confidence", mode="before")
    @classmethod
    def _clean_confidence(cls, v: Any) -> dict[str, float]:
        out: dict[str, float] = {}
        if isinstance(v, dict):
            for k, val in v.items():
                try:
                    out[str(k)] = max(0.0, min(1.0, float(val)))
                except (TypeError, ValueError):
                    continue
        return out


# ---------- Validation report ----------
class ValidationCheck(BaseModel):
    code: str
    passed: bool
    message: str


class ValidationReport(BaseModel):
    checks: list[ValidationCheck]
    flagged_fields: list[str]
    needs_review: bool


# ---------- Invoice API ----------
class InvoiceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    filename: str
    content_type: str
    size_bytes: int
    status: str
    progress: int
    attempts: int
    error_code: str | None = None
    error_message: str | None = None
    ocr_confidence: float | None = None
    extraction: dict | None = None
    validation: dict | None = None
    flagged_fields: list | None = None
    llm_model: str | None = None
    processing_ms: int | None = None
    reviewed_extraction: dict | None = None
    review_note: str | None = None
    reviewed_at: datetime | None = None
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None


class InvoiceList(BaseModel):
    items: list[InvoiceOut]
    total: int
    limit: int
    offset: int


class UploadAccepted(BaseModel):
    id: str
    status: str
    status_url: str


class ReviewRequest(BaseModel):
    """Human correction of extracted fields. All fields optional except at least one."""

    extraction: ExtractedInvoice
    note: str | None = Field(default=None, max_length=1000)


class ReviewOut(BaseModel):
    id: str
    status: str
    reviewed_extraction: dict
    review_note: str | None


class HealthOut(BaseModel):
    status: Literal["ok", "degraded"]
    database: bool
    redis: bool
    storage: bool
    version: str = "0.1.0"
