"""Invoice processing pipeline shared by the Celery worker, API and evaluation scripts."""
from __future__ import annotations

import hashlib
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.database import SessionLocal
from app.extraction import extract_invoice
from app.llm import LLMError, TransientLLMError
from app.models import Invoice
from app.ocr import OCRResult, OCRUnavailableError, ocr_document
from app.schemas import ExtractedInvoice, ValidationReport
from app.storage import StorageError, get_storage
from app.validation import apply_checks_to_extraction, validate_extraction

logger = logging.getLogger(__name__)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class PipelineResult:
    ocr: OCRResult
    extraction: ExtractedInvoice
    report: ValidationReport
    model: str
    processing_ms: int


@dataclass
class PipelineFailure(Exception):
    code: str
    message: str


def process_document(data: bytes, content_type: str | None, filename: str | None) -> PipelineResult:
    """Pure, side-effect-free pipeline: bytes -> OCR -> LLM JSON -> Pydantic -> checks.

    TransientLLMError / StorageError bubble up so callers can retry. Everything else
    (unreadable file, missing Tesseract, invalid LLM output) is wrapped in PipelineFailure.
    """
    started = time.perf_counter()
    try:
        ocr = ocr_document(data, content_type, filename)
    except OCRUnavailableError as exc:
        raise PipelineFailure("ocr_unavailable", str(exc)) from exc
    except ValueError as exc:
        raise PipelineFailure("unreadable_document", str(exc)) from exc

    if not ocr.text.strip():
        raise PipelineFailure("no_text_found", "OCR produced no text; the scan may be blank or too low quality")

    try:
        extraction, model = extract_invoice(ocr.text)
    except TransientLLMError:
        raise
    except LLMError as exc:
        raise PipelineFailure("llm_error", str(exc)) from exc
    except Exception as exc:  # defensive: schema coercion bug or unexpected provider payload
        logger.exception("unexpected extraction failure")
        raise PipelineFailure("llm_error", f"Extraction failed: {exc}") from exc

    report, extraction = apply_checks_to_extraction(extraction, ocr.mean_confidence)
    return PipelineResult(ocr=ocr, extraction=extraction, report=report, model=model, processing_ms=int((time.perf_counter() - started) * 1000))


def build_storage_key(invoice_id: str, filename: str) -> str:
    ext = (filename.rsplit(".", 1)[-1] if "." in filename else "bin").lower()
    ext = "".join(ch for ch in ext if ch.isalnum())[:8] or "bin"
    return f"invoices/{invoice_id}/{uuid.uuid4().hex}.{ext}"


def run_extraction_pipeline(invoice_id: str, session_factory: sessionmaker = SessionLocal) -> str:
    """Worker entrypoint. Returns the terminal invoice status for this attempt."""
    settings = get_settings()
    with session_factory() as db:
        invoice = db.get(Invoice, invoice_id)
        if invoice is None:
            logger.warning("invoice %s no longer exists", invoice_id)
            return "missing"
        if invoice.status in ("reviewed",):
            return invoice.status
        invoice.status = "processing"
        invoice.progress = 5
        invoice.attempts = (invoice.attempts or 0) + 1
        invoice.started_at = utcnow()
        invoice.error_code = None
        invoice.error_message = None
        db.commit()
        storage_key, content_type, filename = invoice.storage_key, invoice.content_type, invoice.filename

    started = time.perf_counter()
    try:
        data = get_storage().get_bytes(storage_key)
        result = process_document(data, content_type, filename)
    except (StorageError, TransientLLMError) as exc:
        # Retryable: put the invoice back in the queue with a diagnostic message.
        with session_factory() as db:
            invoice = db.get(Invoice, invoice_id)
            if invoice is not None and invoice.status not in ("reviewed",):
                invoice.status = "queued"
                invoice.progress = 0
                invoice.error_code = "transient_error"
                invoice.error_message = str(exc)[:1000]
                db.commit()
        logger.warning("transient failure for invoice %s: %s", invoice_id, exc)
        raise
    except PipelineFailure as exc:
        _mark_failed(session_factory, invoice_id, exc.code, exc.message, started)
        return "failed"
    except Exception as exc:  # unexpected -> fail the job, never leave it stuck in processing
        logger.exception("unexpected pipeline error for invoice %s", invoice_id)
        _mark_failed(session_factory, invoice_id, "internal_error", str(exc), started)
        return "failed"

    with session_factory() as db:
        invoice = db.get(Invoice, invoice_id)
        if invoice is None:
            return "missing"
        invoice.ocr_text = result.ocr.text
        invoice.ocr_confidence = result.ocr.mean_confidence
        invoice.extraction = result.extraction.model_dump(mode="json")
        invoice.validation = result.report.model_dump(mode="json")
        invoice.flagged_fields = result.report.flagged_fields
        invoice.llm_model = result.model
        invoice.status = "needs_review" if result.report.needs_review else "completed"
        invoice.progress = 100
        invoice.completed_at = utcnow()
        invoice.processing_ms = int((time.perf_counter() - started) * 1000)
        db.commit()
        return invoice.status


def _mark_failed(session_factory: sessionmaker, invoice_id: str, code: str, message: str, started: float) -> None:
    with session_factory() as db:
        invoice = db.get(Invoice, invoice_id)
        if invoice is None:
            return
        invoice.status = "failed"
        invoice.error_code = code
        invoice.error_message = (message or "")[:1000]
        invoice.completed_at = utcnow()
        invoice.processing_ms = int((time.perf_counter() - started) * 1000)
        db.commit()


def content_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _unused(session: Session) -> None:  # pragma: no cover - typing helper
    assert validate_extraction
