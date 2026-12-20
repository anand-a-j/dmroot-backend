"""
===============================================================================
LEARNING BLUEPRINT — PHASE 0, STEP 5
===============================================================================
WHERE TO ADD / UPDATE:
    app/integrations/instagram/rate_limiter.py
    (Also add `COMMENT_REPLY_LIMIT` in `app/integrations/meta/meta_constants.py`.)

WHAT THIS CODE DOES:
    Provides an atomic Redis Lua sliding-window rate limiter per Instagram
    professional account, covering:
      - Private replies (`acquire_private_reply`: 750/hr * 0.9 = 675/hr)
      - Public comment replies (`acquire_comment_reply`: conservative headroom)
      - Direct messages (`acquire_message`: text / media limits)
      - Proactive usage cooldown when Meta's headers reach >= 80%

WHY IT EXISTS & BUGS FIXED:
    1. Fixed Redis bucket key typos:
         - `"private_key"` -> `"private_reply"`
         - `"send meida"`  -> `"send_media"` (space in Redis key!)
    2. Added `acquire_comment_reply()` needed by Comment-to-DM's public reply action.
    3. Added graceful Redis failure handling:
       If Redis is temporarily unreachable, log a warning and return `0.0`
       (allow Meta's own 429 + retry_after to be the backstop) instead of
       crashing every automation worker with an unhandled `RedisError`.

NOTE FOR `app/integrations/meta/meta_constants.py`:
    Add this constant right next to `PRIVATE_REPLY_POST_LIMIT`:
        COMMENT_REPLY_LIMIT: Final[RateLimit] = RateLimit(
            max_calls=200, window_seconds=3600
        )
    (Conservative per-account ceiling; Meta's Instagram BUC limit scales dynamically
    with 24h impressions and is further protected by `report_usage()` cooldowns.)
===============================================================================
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
