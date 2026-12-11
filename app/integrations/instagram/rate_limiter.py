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

from typing import Any
from uuid import uuid4

from app.core.redis import get_redis
from app.integrations.meta import meta_constants as c
from app.integrations.meta.meta_constants import RateLimit

# KEYS[1] zset key; ARGV: window_ms, limit, unique member.
# Returns 0 when the call is allowed, otherwise milliseconds until a slot frees.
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
        wait_ms = await self._redis.eval(
            _SLIDING_WINDOW_LUA,
            1,
            key,
            effective.window_seconds * 1000,
            effective.max_calls,
            uuid4().hex,
        )
        return max(0.0, float(wait_ms) / 1000.0)

    async def _cooldown_remaining(self, account_id: str) -> float:
        ttl_ms = await self._redis.pttl(
            self._key(
                account_id=account_id,
                bucket="cooldown",
            ),
        )
        return ttl_ms / 1000.0 if ttl_ms and ttl_ms > 0 else 0.0

    async def acquire_private_reply(self, account_id: str) -> float:
        """Seconds to wait before a private reply may be sent (0 = go ahead)."""
        wait = await self._cooldown_remaining(account_id=account_id)
        if wait > 0:
            return wait
        return await self._acquire(
            key=self._key(
                account_id=account_id,
                bucket="private_key",
            ),
            limit=c.PRIVATE_REPLY_POST_LIMIT,
        )

    async def acquire_message(self, account_id: str, *, media: bool = False) -> float:
        """Seconds to wait before a Send API call (0 = go ahead)."""
        wait = await self._cooldown_remaining(account_id=account_id)
        if wait > 0:
            return wait
        limit = c.SEND_MEDIA_LIMIT if media else c.SEND_TEXT_LIMIT
        return await self._acquire(
            key=self._key(
                account_id=account_id,
                bucket="send meida" if media else "send_text",
            ),
            limit=limit,
        )

    async def report_usage(self, account_id: str, usage_percent: int | None) -> None:
        """Back off proactively when Meta's usage headers show a nearly spent quota."""
        if usage_percent is None or usage_percent < c.USAGE_BACKOFF_THRESHOLD_PERCENT:
            return
        await self._redis.set(
            self._key(account_id, "cooldown"),
            "1",
            ex=c.USAGE_BACKOFF_SECONDS,
        )


def get_rate_limiter() -> InstagramRateLimiter:
    return InstagramRateLimiter(redis=get_redis())
