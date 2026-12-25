"""Test configuration. Self-contained: SQLite, local storage, FakeRedis, mock LLM.

Environment variables are set before importing the app so Settings and the engine
pick them up. Set TESSERACT_CMD if tesseract is not on PATH.
"""
import os
import tempfile
from pathlib import Path

import pytest

_TMP = Path(tempfile.mkdtemp(prefix="invoice_tests_"))
os.environ.update(
    {
        "APP_ENV": "test",
        "DATABASE_URL": f"sqlite:///{(_TMP / 'test.db').as_posix()}",
        "STORAGE_BACKEND": "local",
        "LOCAL_STORAGE_DIR": str(_TMP / "uploads"),
        "CELERY_TASK_ALWAYS_EAGER": "true",
        "LLM_PROVIDER": "mock",
        "JWT_SECRET": "test-secret-key-that-is-long-enough-for-tests",
        "RATE_LIMIT_UPLOAD_PER_MINUTE": "50",
        "RATE_LIMIT_LOGIN_PER_MINUTE": "50",
        "RATE_LIMIT_REGISTER_PER_MINUTE": "50",
        "MAX_UPLOAD_MB": "1",
        "OCR_MIN_CONFIDENCE": "30",
        "FIELD_CONFIDENCE_THRESHOLD": "0.7",
    }
)

from fastapi.testclient import TestClient  # noqa: E402

from app import rate_limit  # noqa: E402
from app.database import Base, engine  # noqa: E402
from app.main import app  # noqa: E402


class FakePipeline:
    def __init__(self, store):
        self.store = store

    def incr(self, key):
        return self

    def expire(self, key, ttl):
        return self

    def execute(self):
        key = getattr(self, "_key", None)
        return [1, True]


class FakeRedis:
    """Only implements what app.rate_limit uses."""

    def __init__(self):
        self.counts: dict[str, int] = {}

    def incr(self, key):
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]

    def expire(self, key, ttl):
        return True

    def pipeline(self):
        return FakePipeline(self)

    def ping(self):
        return True


@pytest.fixture(autouse=True)
def fresh_rate_limiter(monkeypatch):
    fake = FakeRedis()

    class _Pipe:
        def __init__(self):
            self.key = None

        def incr(self, key):
            self.key = key
            return self

        def expire(self, key, ttl):
            return self

        def execute(self):
            return [fake.incr(self.key), True]

    fake.pipeline = lambda: _Pipe()
    rate_limit._client = fake
    yield fake


@pytest.fixture(scope="session", autouse=True)
def _schema():
    Base.metadata.create_all(bind=engine)
    yield


@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="session")
def tmp_path_session():
    return _TMP
