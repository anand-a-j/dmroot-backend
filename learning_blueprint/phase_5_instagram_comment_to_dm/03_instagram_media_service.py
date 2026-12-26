"""
===============================================================================
LEARNING BLUEPRINT — PHASE 5, STEP 3
===============================================================================
WHERE TO ADD:
    app/modules/instagram/media_service.py

WHAT THIS CODE DOES:
    Lists posts & reels for a customer's connected Instagram account so the
    frontend can display a visual media picker when configuring Comment-to-DM.
      - Enforces strict tenant isolation (`org_id` + `account_id`).
      - Caches responses in Redis for 5 minutes (`ig:media:{account_id}:{limit}:{after}`)
        so clicking around the UI doesn't burn Meta Graph API rate limits!
      - Safely falls back to live Meta Graph API if Redis is unavailable.
      - Automatically marks `connected_accounts.status = 'expired'` if Meta
        returns `MetaAuthError` (error code 190)!

WHY IT EXISTS:
    Platform-specific business endpoints belong in `app/modules/instagram/`,
    keeping `app/modules/automations/` 100% platform-agnostic (Section 4.B).
===============================================================================
"""

from __future__ import annotations

import json
import logging
from typing import Any
from uuid import UUID

from pydantic import BaseModel

from app.core.database import get_pool
from app.core.exceptions import (
    BadRequestException,
    ExternalServiceException,
    NotFoundException,
)
from app.core.redis import get_redis
from app.core.security import TokenEncryptionError, decrypt_token
from app.integrations.instagram.client import InstagramClient
from app.integrations.meta.errors import MetaApiError, MetaAuthError
from app.integrations.meta.meta_constants import InstagramLoginSetup
from app.modules.connected_accounts import repository as accounts_repo

logger = logging.getLogger(__name__)

_MEDIA_CACHE_TTL_SECONDS = 300  # 5 minutes


class InstagramMediaResponseItem(BaseModel):
    id: str
    caption: str | None = None
    media_type: str | None = None
    media_product_type: str | None = None
    permalink: str | None = None
    thumbnail_url: str | None = None
    media_url: str | None = None
    timestamp: str | None = None
    comments_count: int | None = None


class InstagramMediaListResponse(BaseModel):
    account_id: UUID
    items: list[InstagramMediaResponseItem]
    next_cursor: str | None = None
    cached: bool = False


def _media_cache_key(account_id: UUID, limit: int, after: str | None) -> str:
    return f"ig:media:{account_id}:{limit}:{after or 'first'}"


async def list_account_media(
    *,
    org_id: UUID,
    account_id: UUID,
    limit: int = 25,
    after: str | None = None,
    bypass_cache: bool = False,
) -> InstagramMediaListResponse:
    """List Instagram posts/reels for one active connected account owned by `org_id`."""
    db = get_pool()
    token_ctx = await accounts_repo.get_token_context(
        db,
        org_id=org_id,
        account_id=account_id,
    )
    if token_ctx is None:
        raise NotFoundException(
            "Active connected Instagram account not found for your organization"
        )

    cache_key = _media_cache_key(account_id, limit, after)
    if not bypass_cache:
        try:
            raw = await get_redis().get(cache_key)
            if raw:
                cached_data: dict[str, Any] = json.loads(raw)
                return InstagramMediaListResponse(
                    account_id=account_id,
                    items=[
                        InstagramMediaResponseItem.model_validate(item)
                        for item in cached_data.get("items", [])
                    ],
                    next_cursor=cached_data.get("next_cursor"),
                    cached=True,
                )
        except Exception as exc:
            logger.warning(
                "instagram_media_cache_read_failed",
                extra={"account_id": str(account_id), "error": type(exc).__name__},
            )

    try:
        access_token = decrypt_token(token_ctx["ciphertext"])
    except TokenEncryptionError as exc:
        raise BadRequestException(
            "Stored Instagram credentials could not be read; please reconnect the account"
        ) from exc

    client = InstagramClient(
        access_token=access_token,
        login_setup=InstagramLoginSetup(token_ctx["auth_flow"]),
        account_id=token_ctx["platform_account_id"],
    )

    try:
        media_result = await client.list_media(limit=limit, after=after)
    except MetaAuthError:
        # Token revoked or expired on Meta -> mark account expired immediately!
        await accounts_repo.mark_expired(db, org_id=org_id, account_id=account_id)
        raise BadRequestException(
            "Instagram access token expired or was revoked. Please reconnect the account."
        ) from None
    except MetaApiError as exc:
        logger.warning(
            "instagram_media_list_failed",
            extra={"account_id": str(account_id), "error": str(exc)},
        )
        raise ExternalServiceException(
            "Could not fetch Instagram media from Meta right now"
        ) from None

    items = [
        InstagramMediaResponseItem(
            id=item.id,
            caption=item.caption,
            media_type=item.media_type,
            media_product_type=item.media_product_type,
            permalink=item.permalink,
            thumbnail_url=item.thumbnail_url,
            media_url=item.media_url,
            timestamp=item.timestamp,
            comments_count=item.comments_count,
        )
        for item in media_result.items
    ]

    try:
        await get_redis().set(
            name=cache_key,
            value=json.dumps(
                {
                    "items": [i.model_dump(mode="json") for i in items],
                    "next_cursor": media_result.next_cursor,
                }
            ),
            ex=_MEDIA_CACHE_TTL_SECONDS,
        )
    except Exception as exc:
        logger.warning(
            "instagram_media_cache_write_failed",
            extra={"account_id": str(account_id), "error": type(exc).__name__},
        )

    return InstagramMediaListResponse(
        account_id=account_id,
        items=items,
        next_cursor=media_result.next_cursor,
        cached=False,
    )
