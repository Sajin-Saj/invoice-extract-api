"""Redis-backed fixed-window rate limiting.

Fail-open: if Redis is unavailable the request is allowed and a warning is logged. Rate
limiting protects capacity; it should not take the whole API down with it.
"""
import logging
import time

import redis
from fastapi import HTTPException, Request, status

from app.config import get_settings

logger = logging.getLogger(__name__)
_client: redis.Redis | None = None


def get_redis() -> redis.Redis:
    global _client
    if _client is None:
        _client = redis.Redis.from_url(
            get_settings().redis_url, decode_responses=True, socket_timeout=1.5, socket_connect_timeout=1.5
        )
    return _client


def reset_redis_client() -> None:
    global _client
    _client = None


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def enforce_rate_limit(request: Request, scope: str, identity: str, limit: int, window_seconds: int = 60) -> None:
    """Raise HTTP 429 when `identity` exceeds `limit` requests per window for `scope`."""
    window = int(time.time() // window_seconds)
    key = f"rl:{scope}:{identity}:{window}"
    try:
        r = get_redis()
        pipe = r.pipeline()
        pipe.incr(key)
        pipe.expire(key, window_seconds + 5)
        count, _ = pipe.execute()
    except Exception as exc:  # fail open
        logger.warning("rate limiter unavailable (%s); allowing request", exc)
        return

    remaining = max(0, limit - int(count))
    headers = {"X-RateLimit-Limit": str(limit), "X-RateLimit-Remaining": str(remaining), "X-RateLimit-Reset": str((window + 1) * window_seconds)}
    if int(count) > limit:
        retry_after = max(1, (window + 1) * window_seconds - int(time.time()))
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Rate limit exceeded for {scope}. Retry in {retry_after}s.",
            headers={**headers, "Retry-After": str(retry_after)},
        )
    request.state.rate_limit_headers = headers
