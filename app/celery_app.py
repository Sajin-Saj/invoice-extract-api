"""Celery application and background tasks."""
import logging

from celery import Celery

from app.config import get_settings
from app.llm import TransientLLMError
from app.service import run_extraction_pipeline
from app.storage import StorageError

settings = get_settings()
logger = logging.getLogger(__name__)

celery_app = Celery(
    "invoice_extract",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=["app.celery_app"],
)
celery_app.conf.update(
    task_default_queue="invoices",
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_always_eager=settings.celery_task_always_eager,
    task_eager_propagates=False,
    task_track_started=True,
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    broker_connection_retry_on_startup=True,
    task_time_limit=300,
    task_soft_time_limit=270,
)


@celery_app.task(bind=True, name="invoices.process", max_retries=3)
def process_invoice(self, invoice_id: str) -> str:
    """OCR + LLM extraction job. Retries transient LLM/storage failures with backoff."""
    try:
        return run_extraction_pipeline(invoice_id)
    except (TransientLLMError, StorageError) as exc:
        if self.request.retries >= self.max_retries:
            logger.error("invoice %s failed after %s retries: %s", invoice_id, self.request.retries, exc)
            from app.database import SessionLocal
            from app.service import _mark_failed

            _mark_failed(SessionLocal, invoice_id, "retries_exhausted", str(exc), 0)
            return "failed"
        countdown = min(30, 2 ** (self.request.retries + 1))
        logger.warning("retrying invoice %s in %ss (retry %s): %s", invoice_id, countdown, self.request.retries + 1, exc)
        raise self.retry(exc=exc, countdown=countdown)
