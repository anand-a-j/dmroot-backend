
from __future__ import annotations

from functools import lru_cache

from redis.asyncio import Redis

from app.core.config import settings

_redis: Redis | None = None


def get_redis() -> Redis:
    """
    Return the application-wide Redis client.

    The client is initialized lazily on its first use.
    Redis commands must be awaited.
    """
    global _redis

    if _redis is None:
        _redis = Redis.from_url(
            settings.redis_url,
            encoding="utf-8",
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,
            health_check_interval=30,
            max_connections=20,
        )

    return _redis


async def close_redis() -> None:
    """
    Close the Redis connection pool gracefully.
    """
    global _redis

    if _redis is not None:
        await _redis.aclose()
        _redis = None