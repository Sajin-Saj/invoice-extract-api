"""Application settings loaded from environment variables / .env."""
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "invoice-extract-api"
    app_env: str = "development"

    # Database / queue
    database_url: str = "postgresql+psycopg://invoice:invoice@localhost:5433/invoice"
    redis_url: str = "redis://localhost:6381/0"
    celery_task_always_eager: bool = False

    # Auth
    jwt_secret: str = "change-me-in-production"
    jwt_algorithm: str = "HS256"
    jwt_access_token_minutes: int = 120
    cors_origins: str = "http://localhost:3000,http://localhost:3001"

    # Limits
    max_upload_mb: int = 10
    rate_limit_upload_per_minute: int = 30
    rate_limit_login_per_minute: int = 10

    # Storage
    storage_backend: str = "s3"  # "s3" or "local"
    s3_endpoint_url: str = "http://localhost:9000"
    # URL browsers/clients use to reach S3 when it differs from the in-network endpoint (Docker).
    s3_public_endpoint_url: str = ""
    s3_bucket: str = "invoices"
    s3_access_key: str = "minioadmin"
    s3_secret_key: str = "minioadmin"
    s3_region: str = "us-east-1"
    local_storage_dir: str = "data/uploads"

    # OCR
    tesseract_cmd: str = "tesseract"
    tessdata_prefix: str = ""
    ocr_lang: str = "eng+kor"
    ocr_min_confidence: float = 65.0
    ocr_max_pdf_pages: int = 3

    # LLM
    llm_provider: str = "openai"  # "openai" (any compatible endpoint) or "mock"
    llm_api_key: str = ""
    llm_model: str = "gpt-4o-mini"
    llm_base_url: str = ""
    llm_timeout_seconds: float = 90.0
    llm_max_retries: int = 3
    llm_max_tokens: int = 4096

    # Extraction validation
    field_confidence_threshold: float = 0.7
    total_tolerance: float = 0.05

    # Where generated data lives (used by scripts, not by the API)
    data_dir: Path = Path("data")


@lru_cache
def get_settings() -> Settings:
    return Settings()
