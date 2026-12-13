"""
Redis caching layer for resolved organization entitlements.

Key: org:{org_id}:entitlements
TTL: 15 minutes (settings.entitlement_cache_ttl_seconds)

PostgreSQL is always the source of truth. Any Redis error falls back
safely to PostgreSQL and never grants unauthorized or unlimited access.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import UUID

from pydantic import ValidationError

from app.core.config import settings
from app.core.redis import get_redis
from app.modules.entitlements.schemas import CachedOrgEntitlements

logger = logging.getLogger(__name__)


def entitlement_cache_key(org_id: UUID) -> str:
    return f"org:{org_id}:entitlements"


async def get_cached_entitlements(
    org_id: UUID,
    *,
    now: datetime | None = None,
) -> CachedOrgEntitlements | None:
    """Return cached entitlement limits if valid and not past eligibility window."""
    key = entitlement_cache_key(org_id)
    try:
        raw = await get_redis().get(key)
    except Exception as exc:
        logger.warning(
            "entitlement_cache_read_failed",
            extra={"org_id": str(org_id), "error": type(exc).__name__},
        )
        return None

    if not raw:
        return None

    try:
        cached = CachedOrgEntitlements.model_validate_json(raw)
    except ValidationError:
        logger.warning(
            "entitlement_cache_corrupt_entry",
            extra={"org_id": str(org_id)},
        )
        await invalidate_org_entitlements(org_id)
        return None

    current_time = now or datetime.now(UTC)
    if cached.eligible_until is not None and current_time >= cached.eligible_until:
        return None

    return cached


async def set_cached_entitlements(
    org_id: UUID,
    payload: CachedOrgEntitlements,
    *,
    now: datetime | None = None,
) -> None:
    """Store resolved entitlement map in Redis with bounded TTL."""
    key = entitlement_cache_key(org_id)
    ttl = settings.entitlement_cache_ttl_seconds

    current_time = now or datetime.now(UTC)
    if payload.eligible_until is not None:
        seconds_left = int((payload.eligible_until - current_time).total_seconds())
        if seconds_left <= 0:
            await invalidate_org_entitlements(org_id)
            return
        ttl = min(ttl, max(1, seconds_left))

    try:
        await get_redis().set(
            name=key,
            value=payload.model_dump_json(),
            ex=ttl,
        )
    except Exception as exc:
        logger.warning(
            "entitlement_cache_write_failed",
            extra={"org_id": str(org_id), "error": type(exc).__name__},
        )


async def invalidate_org_entitlements(org_id: UUID) -> None:
    """Invalidate cached entitlements immediately after committed state changes."""
    key = entitlement_cache_key(org_id)
    try:
        await get_redis().delete(key)
    except Exception as exc:
        logger.warning(
            "entitlement_cache_invalidate_failed",
            extra={"org_id": str(org_id), "error": type(exc).__name__},
        )
