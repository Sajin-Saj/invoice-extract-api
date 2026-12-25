"""Minimal OpenAI-compatible chat client with retries and JSON output parsing."""
import json
import logging
import re
import time
from typing import Any

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)


class LLMError(RuntimeError):
    pass


class TransientLLMError(LLMError):
    """Timeout, connection error, 429 or 5xx: safe to retry."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def _extract_json_object(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise LLMError("LLM response did not contain a JSON object")
        try:
            parsed = json.loads(text[start : end + 1])
        except json.JSONDecodeError as exc:
            raise LLMError(f"LLM returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise LLMError("LLM JSON response must be an object")
    return parsed


def chat_json(messages: list[dict[str, str]]) -> tuple[dict[str, Any], str]:
    """Call /chat/completions in JSON mode. Returns (parsed_object, model_name)."""
    settings = get_settings()
    if not settings.llm_api_key:
        raise LLMError("LLM_API_KEY is not configured")
    base = (settings.llm_base_url or "https://api.openai.com/v1").rstrip("/")
    url = f"{base}/chat/completions"
    payload: dict[str, Any] = {
        "model": settings.llm_model,
        "messages": messages,
        "temperature": 0,
        "max_tokens": settings.llm_max_tokens,
        "response_format": {"type": "json_object"},
    }
    headers = {"Authorization": f"Bearer {settings.llm_api_key}", "Content-Type": "application/json"}

    last_error: Exception | None = None
    for attempt in range(settings.llm_max_retries + 1):
        try:
            with httpx.Client(timeout=settings.llm_timeout_seconds) as client:
                response = client.post(url, headers=headers, json=payload)
            if response.status_code == 429 or response.status_code >= 500:
                retry_after = None
                if response.status_code == 429:
                    try:
                        retry_after = float(response.headers.get("retry-after", ""))
                    except ValueError:
                        retry_after = None
                raise TransientLLMError(f"LLM HTTP {response.status_code}: {response.text[:300]}", retry_after=retry_after)
            if response.status_code >= 400:
                raise LLMError(f"LLM HTTP {response.status_code}: {response.text[:300]}")
            body = response.json()
            try:
                content = body["choices"][0]["message"].get("content") or ""
            except (KeyError, IndexError, TypeError) as exc:
                raise LLMError("Unexpected LLM response shape") from exc
            if not content.strip():
                raise LLMError("LLM returned empty content (max_tokens may be too low for a reasoning model)")
            return _extract_json_object(content), str(body.get("model") or settings.llm_model)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            last_error = TransientLLMError(f"LLM transport error: {exc}")
        except TransientLLMError as exc:
            last_error = exc
        if attempt < settings.llm_max_retries:
            delay = min(8.0, 1.0 * (2**attempt))
            if isinstance(last_error, TransientLLMError) and last_error.retry_after:
                delay = max(delay, min(45.0, last_error.retry_after))  # honour server Retry-After (e.g. TPM windows)
            logger.warning("LLM call failed (%s); retrying in %.1fs", last_error, delay)
            time.sleep(delay)
    assert last_error is not None
    raise last_error
