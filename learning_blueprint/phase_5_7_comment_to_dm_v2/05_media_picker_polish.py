"""
===============================================================================
PHASE 5.7A — STEP 5: INSTAGRAM MEDIA PICKER POLISH (Latest 3 + Show All Modal)
===============================================================================

WHERE TO UPDATE:
    `app/modules/instagram/media_service.py`

WHAT THIS CODE DOES:
    Enhances `InstagramMediaResponseItem` and `InstagramMediaListResponse` with
    4 small frontend-ready helper fields while keeping 100% backward compatibility:
      - `display_type`: normalized `"reel"` | `"post"` | `"carousel"` | `"video"`
      - `preview_image_url`: `thumbnail_url or media_url` (Meta puts video posters
        in `thumbnail_url` and photo URLs in `media_url`!)
      - `caption_preview`: clean 120-character single-line caption excerpt
      - `has_more`: boolean (`next_cursor is not None`) for infinite scroll modal!

HOW THE FRONTEND USES THIS EXISTING ENDPOINT (ZERO NEW ROUTES NEEDED!):
    1. Initial card UI (latest 3 posts/reels):
       `GET /api/v1/connected-accounts/instagram/{account_id}/media?limit=3`
    2. "Show All" paginated modal (multi-select):
       - Page 1: `GET /api/v1/connected-accounts/instagram/{account_id}/media?limit=20`
       - Next page on scroll: `...?limit=20&after=<next_cursor>` (while `has_more == true`)
    3. Notice our Redis cache key `ig:media:{account_id}:{limit}:{after}` ALREADY
       caches `limit=3` and `limit=20` separately for 5 minutes (safe for Meta's
       short-lived CDN media URLs)!

WHY IT EXISTS:
    Removes messy `media_type` / `media_product_type` / `thumbnail_url vs media_url`
    guessing from your frontend React/Flutter code!
===============================================================================
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Literal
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

_MEDIA_CACHE_TTL_SECONDS = 300  # 5 minutes (safe for Meta signed CDN URLs)
_WHITESPACE_RE = re.compile(r"\s+")


def _resolve_display_type(
    media_type: str | None,
    media_product_type: str | None,
) -> Literal["reel", "post", "carousel", "video"]:
    product = (media_product_type or "").upper()
    mtype = (media_type or "").upper()
    if product == "REELS":
        return "reel"
    if mtype == "CAROUSEL_ALBUM":
        return "carousel"
    if mtype == "VIDEO":
        return "video"
    return "post"


def _build_caption_preview(caption: str | None, max_len: int = 120) -> str | None:
    if not caption:
        return None
    cleaned = _WHITESPACE_RE.sub(" ", caption).strip()
    if not cleaned:
        return None
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max_len - 1].rstrip() + "…"


class InstagramMediaResponseItem(BaseModel):
    id: str
    caption: str | None = None
    caption_preview: str | None = None
    media_type: str | None = None
    media_product_type: str | None = None
    display_type: Literal["reel", "post", "carousel", "video"] = "post"
    permalink: str | None = None
    thumbnail_url: str | None = None
    media_url: str | None = None
    preview_image_url: str | None = None
    timestamp: str | None = None
    comments_count: int | None = None


class InstagramMediaListResponse(BaseModel):
    account_id: UUID
    items: list[InstagramMediaResponseItem]
    next_cursor: str | None = None
    has_more: bool = False
    cached: bool = False


def _media_cache_key(account_id: UUID, limit: int, after: str | None) -> str:
    return f"ig:media:v2:{account_id}:{limit}:{after or 'first'}"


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
        db=db,
        org_id=org_id,
        account_id=account_id,
    )
    if token_ctx is None:
        raise NotFoundException(
            "Active connected Instagram account not found for your organization"
        )

    cache_key = _media_cache_key(
        account_id=account_id,
        limit=limit,
        after=after,
    )

    if not bypass_cache:
        try:
            raw = await get_redis().get(cache_key)
            if raw:
                cached_data: dict[str, Any] = json.loads(raw)
                next_cur = cached_data.get("next_cursor")
                return InstagramMediaListResponse(
                    account_id=account_id,
                    items=[
                        InstagramMediaResponseItem.model_validate(item)
                        for item in cached_data.get("items", [])
                    ],
                    next_cursor=next_cur,
                    has_more=bool(next_cur),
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
        await accounts_repo.mark_expired(
            db=db,
            org_id=org_id,
            account_id=account_id,
        )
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
            caption_preview=_build_caption_preview(item.caption),
            media_type=item.media_type,
            media_product_type=item.media_product_type,
            display_type=_resolve_display_type(
                item.media_type, item.media_product_type
            ),
            permalink=item.permalink,
            thumbnail_url=item.thumbnail_url,
            media_url=item.media_url,
            preview_image_url=item.thumbnail_url or item.media_url,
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
        has_more=bool(media_result.next_cursor),
        cached=False,
    )
