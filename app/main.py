"""FastAPI application: JWT auth, invoice upload, status/review endpoints."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from io import BytesIO

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.celery_app import process_invoice
from app.config import Settings, get_settings
from app.database import get_db
from app.models import Invoice, User
from app.rate_limit import client_ip, enforce_rate_limit, get_redis
from app.schemas import (
    HealthOut,
    InvoiceList,
    InvoiceOut,
    RegisterRequest,
    ReviewOut,
    ReviewRequest,
    TokenResponse,
    UploadAccepted,
    UserOut,
)
from app.security import create_access_token, get_current_user, hash_password, verify_password
from app.service import build_storage_key, content_sha256, utcnow
from app.storage import LocalStorage, S3Storage, StorageError, get_storage
from app.validation import apply_checks_to_extraction

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("invoice_extract")
settings = get_settings()

ALLOWED_TYPES = {
    "pdf": "application/pdf",
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "tif": "image/tiff",
    "tiff": "image/tiff",
    "webp": "image/webp",
}
EXTENSION_TYPES = {ext: mime for ext, mime in ALLOWED_TYPES.items()}


def sniff_document_type(data: bytes) -> str | None:
    """Detect the real file type from magic bytes (never trust the filename/MIME alone)."""
    if data[:5] == b"%PDF-":
        return "application/pdf"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] in (b"II*\x00", b"MM\x00*"):
        return "image/tiff"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


@asynccontextmanager
async def lifespan(app: FastAPI):
    storage = get_storage()
    if isinstance(storage, LocalStorage):
        storage.root.mkdir(parents=True, exist_ok=True)
    else:
        # Bucket creation is idempotent; on AWS the bucket usually already exists (Terraform).
        for attempt in range(3):
            try:
                await run_in_threadpool(storage.ensure_bucket)
                break
            except Exception as exc:  # pragma: no cover - depends on external S3 availability
                logger.warning("S3 not ready (attempt %s/3): %s", attempt + 1, exc)
                await asyncio.sleep(1)
    yield


app = FastAPI(
    title="Invoice Extract API",
    version="0.1.0",
    description=(
        "Upload an invoice or receipt, get back validated JSON. "
        "FastAPI + Celery + Redis + PostgreSQL + S3-compatible storage + Tesseract + an LLM constrained by a Pydantic schema."
    ),
    lifespan=lifespan,
)
origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=True, allow_methods=["*"], allow_headers=["*"])


# ---------------------------------------------------------------- health
@app.get("/healthz", response_model=HealthOut, tags=["system"])
def healthz(db: Session = Depends(get_db)) -> HealthOut:
    db_ok = True
    try:
        db.execute(text("SELECT 1"))
    except Exception:
        db_ok = False
    redis_ok = True
    try:
        get_redis().ping()
    except Exception:
        redis_ok = False
    storage_ok = True
    storage = get_storage()
    try:
        if isinstance(storage, S3Storage):
            storage.client.head_bucket(Bucket=storage.bucket)
        else:
            storage.root.mkdir(parents=True, exist_ok=True)
    except Exception:
        storage_ok = False
    return HealthOut(status="ok" if all((db_ok, redis_ok, storage_ok)) else "degraded", database=db_ok, redis=redis_ok, storage=storage_ok)


# ---------------------------------------------------------------- auth
@app.post("/api/v1/auth/register", response_model=UserOut, status_code=status.HTTP_201_CREATED, tags=["auth"])
def register(payload: RegisterRequest, request: Request, db: Session = Depends(get_db)) -> User:
    enforce_rate_limit(request, "register", client_ip(request), limit=10, window_seconds=60)
    email = payload.email.strip().lower()
    if db.scalar(select(User).where(User.email == email)):
        raise HTTPException(status.HTTP_409_CONFLICT, "An account with this email already exists")
    user = User(email=email, hashed_password=hash_password(payload.password))
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


@app.post("/api/v1/auth/token", response_model=TokenResponse, tags=["auth"])
def login(request: Request, form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)) -> TokenResponse:
    enforce_rate_limit(request, "login", client_ip(request), limit=settings.rate_limit_login_per_minute, window_seconds=60)
    email = form.username.strip().lower()
    user = db.scalar(select(User).where(User.email == email))
    if user is None or not verify_password(form.password, user.hashed_password):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Incorrect email or password", headers={"WWW-Authenticate": "Bearer"})
    token, expires_in = create_access_token(user.id)
    return TokenResponse(access_token=token, expires_in=expires_in)


@app.get("/api/v1/auth/me", response_model=UserOut, tags=["auth"])
def me(user: User = Depends(get_current_user)) -> User:
    return user


# ---------------------------------------------------------------- invoices
@app.post(
    "/api/v1/invoices",
    response_model=UploadAccepted,
    status_code=status.HTTP_202_ACCEPTED,
    tags=["invoices"],
    responses={413: {"description": "File too large"}, 415: {"description": "Unsupported document type"}, 429: {"description": "Rate limited"}},
)
async def upload_invoice(
    request: Request,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UploadAccepted:
    enforce_rate_limit(request, "upload", user.id, limit=settings.rate_limit_upload_per_minute, window_seconds=60)
    max_bytes = settings.max_upload_mb * 1024 * 1024
    data = await file.read(max_bytes + 1)
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Uploaded file is empty")
    if len(data) > max_bytes:
        raise HTTPException(413, f"File exceeds {settings.max_upload_mb} MB limit")

    sniffer = sniff_document_type(data)
    ext = (file.filename or "").rsplit(".", 1)[-1].lower() if "." in (file.filename or "") else ""
    declared = EXTENSION_TYPES.get(ext)
    if sniffer is None and declared is None:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Supported types: PDF, PNG, JPEG, TIFF, WebP")
    # Sniffed bytes win. If they disagree with the extension, reject rather than trusting the name.
    if sniffer is not None and declared is not None and sniffer != declared:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "File extension does not match file contents")
    content_type = sniffer or declared
    assert content_type is not None

    invoice = Invoice(
        user_id=user.id,
        filename=(file.filename or "upload")[:255],
        content_type=content_type,
        size_bytes=len(data),
        sha256=content_sha256(data),
        storage_key="",
        status="queued",
    )
    invoice.storage_key = build_storage_key(invoice.id, invoice.filename)
    db.add(invoice)
    db.flush()
    try:
        await run_in_threadpool(get_storage().put_bytes, invoice.storage_key, data, content_type)
    except StorageError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Object storage is unavailable; try again shortly") from exc
    db.commit()

    try:
        await run_in_threadpool(process_invoice.delay, invoice.id)
    except Exception as exc:
        logger.exception("failed to enqueue invoice %s", invoice.id)
        invoice.status = "failed"
        invoice.error_code = "queue_unavailable"
        invoice.error_message = "Could not enqueue the extraction job"
        db.commit()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Job queue is unavailable; try again shortly") from exc

    db.refresh(invoice)
    return UploadAccepted(id=invoice.id, status=invoice.status, status_url=f"/api/v1/invoices/{invoice.id}")


@app.get("/api/v1/invoices", response_model=InvoiceList, tags=["invoices"])
def list_invoices(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    status_filter: str | None = Query(None, alias="status"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> InvoiceList:
    stmt = select(Invoice).where(Invoice.user_id == user.id)
    count_stmt = select(func.count()).select_from(Invoice).where(Invoice.user_id == user.id)
    if status_filter:
        stmt = stmt.where(Invoice.status == status_filter)
        count_stmt = count_stmt.where(Invoice.status == status_filter)
    total = db.scalar(count_stmt) or 0
    rows = db.scalars(stmt.order_by(Invoice.created_at.desc()).limit(limit).offset(offset)).all()
    return InvoiceList(items=[InvoiceOut.model_validate(r) for r in rows], total=total, limit=limit, offset=offset)


def _get_owned_invoice(invoice_id: str, user: User, db: Session) -> Invoice:
    invoice = db.get(Invoice, invoice_id)
    if invoice is None or invoice.user_id != user.id:
        # Same 404 for missing and not-owned so IDs cannot be enumerated.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Invoice not found")
    return invoice


@app.get("/api/v1/invoices/{invoice_id}", response_model=InvoiceOut, tags=["invoices"])
def get_invoice(invoice_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> Invoice:
    return _get_owned_invoice(invoice_id, user, db)


@app.get("/api/v1/invoices/{invoice_id}/file", tags=["invoices"])
def download_invoice(invoice_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    invoice = _get_owned_invoice(invoice_id, user, db)
    storage = get_storage()
    url = storage.presigned_url(invoice.storage_key)
    if url:
        return RedirectResponse(url, status_code=status.HTTP_307_TEMPORARY_REDIRECT)
    try:
        data = storage.get_bytes(invoice.storage_key)
    except StorageError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Stored file is unavailable") from exc
    return StreamingResponse(
        BytesIO(data),
        media_type=invoice.content_type,
        headers={"Content-Disposition": f'inline; filename="{invoice.filename.replace(chr(34), "")}"'},
    )


@app.post("/api/v1/invoices/{invoice_id}/review", response_model=ReviewOut, tags=["invoices"])
def review_invoice(invoice_id: str, payload: ReviewRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> ReviewOut:
    invoice = _get_owned_invoice(invoice_id, user, db)
    if invoice.status not in ("completed", "needs_review", "reviewed") or invoice.extraction is None:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Invoice in status '{invoice.status}' cannot be reviewed yet")
    report, corrected = apply_checks_to_extraction(payload.extraction, invoice.ocr_confidence or 0.0)
    invoice.reviewed_extraction = corrected.model_dump(mode="json")
    invoice.review_note = payload.note
    invoice.reviewed_at = utcnow()
    invoice.status = "reviewed"
    invoice.validation = report.model_dump(mode="json")
    invoice.flagged_fields = report.flagged_fields
    db.commit()
    return ReviewOut(id=invoice.id, status=invoice.status, reviewed_extraction=invoice.reviewed_extraction, review_note=invoice.review_note)


@app.exception_handler(ValueError)
async def value_error_handler(request: Request, exc: ValueError) -> JSONResponse:  # pragma: no cover
    return JSONResponse(status_code=400, content={"detail": str(exc)})
