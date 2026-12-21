"""
Per-account rate limiting for Instagram sends.

How it is used (by the outgoing-message task, added with the automation engine):

    wait = await limiter.acquire_private_reply(account_id)
    if wait > 0:
        raise self.retry(countdown=wait)   # work waits in the queue, never fails
    result = await client.send_private_reply(...)
    await limiter.report_usage(account_id, result.usage_percent)

Limits come from meta_constants.py (with a safety factor) so a Meta policy
change is a one-line edit. Sliding window in a Lua script, so the check and
the count are atomic across workers. Window times use the Redis server clock.
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import uuid4

from app.core.redis import get_redis
from app.integrations.meta import meta_constants as c
from app.integrations.meta.meta_constants import RateLimit

logger = logging.getLogger(__name__)

# Fallback constant until you add COMMENT_REPLY_LIMIT to meta_constants.py.
_DEFAULT_COMMENT_REPLY_LIMIT = RateLimit(max_calls=200, window_seconds=3600)

# Atomic Redis sliding window (uses Redis server TIME so worker clock skew can't drift).
_SLIDING_WINDOW_LUA = """
local t = redis.call('TIME')
local now = t[1] * 1000 + math.floor(t[2] / 1000)
local window = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - window)
if redis.call('ZCARD', KEYS[1]) < limit then
  redis.call('ZADD', KEYS[1], now, ARGV[3])
  redis.call('PEXPIRE', KEYS[1], window)
  return 0
end
local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
return math.max(1, tonumber(oldest[2]) + window - now)
"""


class InstagramRateLimiter:
    def __init__(self, redis: Any) -> None:
        self._redis = redis

    @staticmethod
    def _key(account_id: str, bucket: str) -> str:
        return f"rl:instagram:{account_id}:{bucket}"

    async def _acquire(self, key: str, limit: RateLimit) -> float:
        effective = limit.with_headroom()
        try:
            wait_ms = await self._redis.eval(
                _SLIDING_WINDOW_LUA,
                1,
                key,
                effective.window_seconds * 1000,
                effective.max_calls,
                uuid4().hex,
            )
            return max(0.0, float(wait_ms) / 1000.0)
        except Exception as exc:
            # Never crash automation workers solely because Redis cache is down;
            # Meta 429 responses still trigger backoff via MetaRateLimitError.
            logger.warning(
                "instagram_rate_limiter_redis_unavailable",
                extra={"bucket": key, "error": type(exc).__name__},
            )
            return 0.0

    async def _cooldown_remaining(self, account_id: str) -> float:
        try:
            ttl_ms = await self._redis.pttl(
                self._key(account_id=account_id, bucket="cooldown")
            )
            return ttl_ms / 1000.0 if ttl_ms and ttl_ms > 0 else 0.0
        except Exception as exc:
            logger.warning(
                "instagram_rate_limiter_cooldown_check_failed",
                extra={"account_id": account_id, "error": type(exc).__name__},
            )
            return 0.0

    async def acquire_private_reply(self, account_id: str) -> float:
        """Seconds to wait before sending a Private Reply (0.0 = allowed now)."""
        wait = await self._cooldown_remaining(account_id=account_id)
        if wait > 0:
            return wait
        return await self._acquire(
            key=self._key(account_id=account_id, bucket="private_reply"),
            limit=c.PRIVATE_REPLY_POST_LIMIT,
        )

    async def acquire_comment_reply(self, account_id: str) -> float:
        """Seconds to wait before posting a public comment reply (0.0 = allowed now)."""
        wait = await self._cooldown_remaining(account_id=account_id)
        if wait > 0:
            return wait
        limit = getattr(c, "COMMENT_REPLY_LIMIT", _DEFAULT_COMMENT_REPLY_LIMIT)
        return await self._acquire(
            key=self._key(account_id=account_id, bucket="comment_reply"),
            limit=limit,
        )

    async def acquire_message(self, account_id: str, *, media: bool = False) -> float:
        """Seconds to wait before sending a standard DM (0.0 = allowed now)."""
        wait = await self._cooldown_remaining(account_id=account_id)
        if wait > 0:
            return wait
        limit = c.SEND_MEDIA_LIMIT if media else c.SEND_TEXT_LIMIT
        return await self._acquire(
            key=self._key(
                account_id=account_id,
                bucket="send_media" if media else "send_text",
            ),
            limit=limit,
        )

    async def report_usage(self, account_id: str, usage_percent: int | None) -> None:
        """Back off proactively when Meta headers indicate >= 80% quota consumption."""
        if usage_percent is None or usage_percent < c.USAGE_BACKOFF_THRESHOLD_PERCENT:
            return
        try:
            await self._redis.set(
                self._key(account_id, "cooldown"),
                "1",
                ex=c.USAGE_BACKOFF_SECONDS,
            )
        except Exception as exc:
            logger.warning(
                "instagram_rate_limiter_report_usage_failed",
                extra={"account_id": account_id, "error": type(exc).__name__},
            )


def get_rate_limiter() -> InstagramRateLimiter:
    return InstagramRateLimiter(redis=get_redis())
