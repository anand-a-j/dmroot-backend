"""
===============================================================================
LEARNING BLUEPRINT — PHASE 5, STEP 2
===============================================================================
WHERE TO ADD:
    Add these dataclasses & methods into `app/integrations/instagram/client.py`
    (inside `class InstagramClient`).

WHAT THIS CODE DOES:
    Adds the 3 Instagram Graph API methods required by Comment-to-DM:
      1. `reply_to_comment(comment_id, message)` -> `POST /{comment_id}/replies`
         Posts a public threaded reply beneath a user's comment.
      2. `list_media(limit=25, after=None)` -> `GET /{account_id}/media`
         Lists the account's posts & reels for the frontend media picker!
      3. `get_comment(comment_id)` -> `GET /{comment_id}?fields=id,text,timestamp,media`
         Fallback lookup when an incoming webhook omits `media.id`.

WHY IT EXISTS:
    Keeps ALL Meta HTTP details strictly inside `app/integrations/instagram/client.py`
    so action handlers and services never construct Graph URLs themselves!
    Remember: `InstagramClient` does NOT rate-limit or check billing—callers do!
===============================================================================
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.integrations.meta.errors import MetaApiError, MetaInvalidRequestError
from app.integrations.meta.http import graph_request


# -----------------------------------------------------------------------------
# Add these dataclasses near `SendResult` and `TokenRefresh` in `client.py`
# -----------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class CommentReplyResult:
    reply_id: str | None
    usage_percent: int | None


@dataclass(frozen=True, slots=True)
class InstagramMediaItem:
    id: str
    caption: str | None
    media_type: str | None  # "IMAGE" | "VIDEO" | "CAROUSEL_ALBUM"
    media_product_type: str | None  # "FEED" | "REELS" | "AD" | "STORY"
    permalink: str | None
    thumbnail_url: str | None
    media_url: str | None
    timestamp: str | None
    comments_count: int | None


@dataclass(frozen=True, slots=True)
class MediaListResult:
    items: tuple[InstagramMediaItem, ...]
    next_cursor: str | None
    usage_percent: int | None


@dataclass(frozen=True, slots=True)
class CommentDetails:
    id: str
    text: str | None
    media_id: str | None
    timestamp: str | None


# -----------------------------------------------------------------------------
# Add these 3 methods INSIDE `class InstagramClient` in `client.py`
# -----------------------------------------------------------------------------
class _InstagramClientPhase5Methods:
    """Reference container showing exact methods to add inside `InstagramClient`."""

    _base: str
    _token: str
    _account_id: str

    async def reply_to_comment(
        self,
        *,
        comment_id: str,
        message: str,
    ) -> CommentReplyResult:
        """
        Post a public threaded reply to an Instagram comment.
        Official endpoint: POST /{ig-comment-id}/replies
        Required scope: instagram_business_manage_comments / instagram_manage_comments
        """
        if not comment_id or not comment_id.strip():
            raise MetaInvalidRequestError("comment_id is required")
        cleaned = message.strip()
        if not cleaned:
            raise MetaInvalidRequestError("Comment reply message is empty")
        if len(cleaned) > 300:
            raise MetaInvalidRequestError("Comment reply message exceeds 300 chars")

        result = await graph_request(
            "POST",
            f"{self._base}/{comment_id}/replies",
            data={"message": cleaned},
            access_token=self._token,
        )
        return CommentReplyResult(
            reply_id=result.data.get("id"),
            usage_percent=result.usage_percent,
        )

    async def list_media(
        self,
        *,
        limit: int = 25,
        after: str | None = None,
    ) -> MediaListResult:
        """
        Fetch posts and reels for the connected Instagram Professional account.
        Official endpoint: GET /{ig-user-id}/media
        """
        fields = (
            "id,caption,media_type,media_product_type,permalink,"
            "thumbnail_url,media_url,timestamp,comments_count"
        )
        params: dict[str, Any] = {
            "fields": fields,
            "limit": max(1, min(limit, 50)),
        }
        if after:
            params["after"] = after

        result = await graph_request(
            "GET",
            f"{self._base}/{self._account_id}/media",
            params=params,
            access_token=self._token,
        )
        raw_items = result.data.get("data") or []
        items: list[InstagramMediaItem] = []
        for entry in raw_items:
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            items.append(
                InstagramMediaItem(
                    id=str(entry["id"]),
                    caption=entry.get("caption"),
                    media_type=entry.get("media_type"),
                    media_product_type=entry.get("media_product_type"),
                    permalink=entry.get("permalink"),
                    thumbnail_url=entry.get("thumbnail_url"),
                    media_url=entry.get("media_url"),
                    timestamp=entry.get("timestamp"),
                    comments_count=(
                        int(entry["comments_count"])
                        if entry.get("comments_count") is not None
                        else None
                    ),
                )
            )

        paging = result.data.get("paging") or {}
        cursors = paging.get("cursors") or {}
        next_cursor = cursors.get("after") if paging.get("next") else None

        return MediaListResult(
            items=tuple(items),
            next_cursor=next_cursor,
            usage_percent=result.usage_percent,
        )

    async def get_comment(self, *, comment_id: str) -> CommentDetails:
        """
        Hydrate comment details (specifically `media.id`) if omitted from webhook payload.
        Official endpoint: GET /{ig-comment-id}?fields=id,text,timestamp,media
        """
        if not comment_id or not comment_id.strip():
            raise MetaInvalidRequestError("comment_id is required")

        result = await graph_request(
            "GET",
            f"{self._base}/{comment_id}",
            params={"fields": "id,text,timestamp,media"},
            access_token=self._token,
        )
        cid = result.data.get("id")
        if not cid:
            raise MetaApiError("Meta returned no comment details")
        media = result.data.get("media") or {}
        return CommentDetails(
            id=str(cid),
            text=result.data.get("text"),
            media_id=str(media["id"]) if media.get("id") else None,
            timestamp=result.data.get("timestamp"),
        )
