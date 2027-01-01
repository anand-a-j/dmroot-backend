"""
1. `reply_to_comment(comment_id, message)` -> `POST /{comment_id}/replies`
   Posts a public threaded reply beneath a user's comment.
2. `list_media(limit=25, after=None)` -> `GET /{account_id}/media`
   Lists the account's posts & reels for the frontend media picker!
3. `get_comment(comment_id)` -> `GET /{comment_id}?fields=id,text,timestamp,media`
   Fallback lookup when an incoming webhook omits `media.id`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from app.core.config import settings
from app.integrations.meta import meta_constants as c
from app.integrations.meta.errors import MetaApiError, MetaInvalidRequestError
from app.integrations.meta.http import graph_request
from app.integrations.meta.meta_constants import InstagramLoginSetup


@dataclass(frozen=True, slots=True)
class SendResult:
    message_id: str | None
    recipient_id: str | None
    usage_percent: int | None


@dataclass(frozen=True, slots=True)
class TokenRefresh:
    access_token: str
    expires_at: datetime | None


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


@dataclass(frozen=True, slots=True)
class InstagramButton:
    """One validated Button Template button (`postback` or `web_url`)."""

    type: Literal["postback", "web_url"]
    title: str
    payload: str | None = None
    url: str | None = None

    def to_meta_dict(self) -> dict[str, str]:
        title = self.title.strip()
        if not title:
            raise MetaInvalidRequestError("Button title must not be empty")
        if len(title) > c.MAX_BUTTON_TITLE_LENGTH:
            raise MetaInvalidRequestError(
                f"Button title exceeds Meta's {c.MAX_BUTTON_TITLE_LENGTH}-character limit"
            )

        if self.type == "postback":
            if not self.payload or not self.payload.strip():
                raise MetaInvalidRequestError("Postback button requires a payload")
            if len(self.payload) > c.MAX_POSTBACK_PAYLOAD_LENGTH:
                raise MetaInvalidRequestError(
                    f"Postback payload exceeds Meta's {c.MAX_POSTBACK_PAYLOAD_LENGTH}-character limit"
                )
            return {
                "type": "postback",
                "title": title,
                "payload": self.payload,
            }

        if self.type == "web_url":
            if not self.url or not self.url.strip().startswith(("http://", "https://")):
                raise MetaInvalidRequestError("web_url button requires an http(s) URL")
            return {
                "type": "web_url",
                "title": title,
                "url": self.url.strip(),
            }

        raise MetaInvalidRequestError(f"Unsupported Instagram button type: {self.type}")


@dataclass(frozen=True, slots=True)
class InstagramQuickReply:
    """One validated Instagram Quick Reply button (text type only)."""

    title: str
    payload: str

    def to_meta_dict(self) -> dict[str, str]:
        title = self.title.strip()
        if not title or len(title) > c.MAX_BUTTON_TITLE_LENGTH:
            raise MetaInvalidRequestError(
                f"Quick reply title must be 1..{c.MAX_BUTTON_TITLE_LENGTH} characters"
            )
        if not self.payload or len(self.payload) > c.MAX_POSTBACK_PAYLOAD_LENGTH:
            raise MetaInvalidRequestError(
                f"Quick reply payload must be 1..{c.MAX_POSTBACK_PAYLOAD_LENGTH} characters"
            )
        return {
            "content_type": "text",
            "title": title,
            "payload": self.payload,
        }


@dataclass(frozen=True, slots=True)
class InstagramUserProfile:
    """Subset of official Instagram User Profile API response (`GET /{IGSID}`)."""

    igsid: str
    name: str | None
    username: str | None
    is_user_follow_business: bool | None
    usage_percent: int | None


class InstagramClient:
    def __init__(
        self,
        *,
        access_token: str,
        login_setup: InstagramLoginSetup,
        account_id: str,
    ) -> None:
        self._token = access_token
        self._setup = login_setup
        self._account_id = account_id

    def __repr__(self) -> str:
        return (
            f"InstagramClient(account_id={self._account_id!r}, "
            f"setup={self._setup.value!r})"
        )

    _token: str
    _account_id: str

    @property
    def _base(self) -> str:
        host = (
            c.INSTAGRAM_GRAPH_BASE_URL
            if self._setup is InstagramLoginSetup.INSTAGRAM_LOGIN
            else c.FACEBOOK_GRAPH_BASE_URL
        )
        return f"{host}/{settings.meta_api_version}"

    # Webhook subscription (per account; fields cannot be chosen per account
    # in the dashboard, so this is what makes Meta send us this account's events)

    async def subscribe_webhooks(
        self, fields: Sequence[str] = c.INSTAGRAM_WEBHOOK_FIELDS
    ) -> None:
        result = await graph_request(
            "POST",
            f"{self._base}/{self._account_id}/subscribed_apps",
            params={"subscribed_fields": ",".join(fields)},
            access_token=self._token,
        )
        if result.data.get("success") is not True:
            raise MetaApiError("Webhook subscription was not confirmed")

    async def unsubscribe_webhooks(self) -> None:
        result = await graph_request(
            "DELETE",
            f"{self._base}/{self._account_id}/subscribed_apps",
            access_token=self._token,
        )
        if result.data.get("success") is not True:
            raise MetaApiError("Webhook unsubscription was not confirmed")

    # Messaging
    async def send_private_reply(self, *, comment_id: str, text: str) -> SendResult:
        """Reply to a comment by DM. One per comment, within 7 days of it."""
        return await self._send({"comment_id": comment_id}, text)

    async def send_private_reply_with_buttons(
        self,
        *,
        comment_id: str,
        text: str,
        buttons: Sequence[InstagramButton],
    ) -> SendResult:
        """Send an interactive Opening DM linked to a comment via Button Template."""
        return await self._send_button_template_raw(
            recipient={"comment_id": comment_id},
            text=text,
            buttons=buttons,
        )

    async def send_private_reply_with_quick_replies(
        self,
        *,
        comment_id: str,
        text: str,
        quick_replies: Sequence[InstagramQuickReply],
    ) -> SendResult:
        """Send an Opening DM linked to a comment with Quick Replies."""
        return await self._send_quick_replies_raw(
            recipient={"comment_id": comment_id},
            text=text,
            quick_replies=quick_replies,
        )

    async def send_message(self, *, recipient_id: str, text: str) -> SendResult:
        """Message a user inside the 24-hour window after their last message."""
        return await self._send({"id": recipient_id}, text)

    async def send_button_template(
        self,
        *,
        recipient_id: str,
        text: str,
        buttons: Sequence[InstagramButton],
    ) -> SendResult:
        """Send a Button Template DM (up to 3 buttons) inside an open 24h window."""
        return await self._send_button_template_raw(
            recipient={"id": recipient_id},
            text=text,
            buttons=buttons,
        )

    async def send_quick_replies(
        self,
        *,
        recipient_id: str,
        text: str,
        quick_replies: Sequence[InstagramQuickReply],
    ) -> SendResult:
        """Send text with up to 13 Quick Replies inside an open 24h window."""
        return await self._send_quick_replies_raw(
            recipient={"id": recipient_id},
            text=text,
            quick_replies=quick_replies,
        )

    async def _send_button_template_raw(
        self,
        *,
        recipient: dict[str, str],
        text: str,
        buttons: Sequence[InstagramButton],
    ) -> SendResult:
        cleaned = text.strip()
        if not cleaned:
            raise MetaInvalidRequestError("Button template text is empty")
        if len(cleaned) > c.MAX_MESSAGE_TEXT_LENGTH:
            raise MetaInvalidRequestError("Button template text exceeds max length")
        if not buttons or len(buttons) > c.MAX_TEMPLATE_BUTTONS:
            raise MetaInvalidRequestError(
                f"Button template requires 1 to {c.MAX_TEMPLATE_BUTTONS} buttons"
            )

        body: dict[str, Any] = {
            "recipient": recipient,
            "message": {
                "attachment": {
                    "type": "template",
                    "payload": {
                        "template_type": "button",
                        "text": cleaned,
                        "buttons": [btn.to_meta_dict() for btn in buttons],
                    },
                }
            },
        }
        result = await graph_request(
            "POST",
            f"{self._base}/{self._account_id}/messages",
            json_body=body,
            access_token=self._token,
        )
        return SendResult(
            message_id=result.data.get("message_id"),
            recipient_id=result.data.get("recipient_id"),
            usage_percent=result.usage_percent,
        )

    async def _send_quick_replies_raw(
        self,
        *,
        recipient: dict[str, str],
        text: str,
        quick_replies: Sequence[InstagramQuickReply],
    ) -> SendResult:
        cleaned = text.strip()
        if not cleaned:
            raise MetaInvalidRequestError("Message text is empty")
        if len(cleaned) > c.MAX_MESSAGE_TEXT_LENGTH:
            raise MetaInvalidRequestError("Message text exceeds max length")
        if not quick_replies or len(quick_replies) > c.MAX_QUICK_REPLIES:
            raise MetaInvalidRequestError(
                f"Quick replies require 1 to {c.MAX_QUICK_REPLIES} items"
            )

        body: dict[str, Any] = {
            "recipient": recipient,
            "message": {
                "text": cleaned,
                "quick_replies": [qr.to_meta_dict() for qr in quick_replies],
            },
        }
        result = await graph_request(
            "POST",
            f"{self._base}/{self._account_id}/messages",
            json_body=body,
            access_token=self._token,
        )
        return SendResult(
            message_id=result.data.get("message_id"),
            recipient_id=result.data.get("recipient_id"),
            usage_percent=result.usage_percent,
        )

    async def get_user_profile(self, *, igsid: str) -> InstagramUserProfile:
        """
        Fetch consented user profile including official follow status.
        Official endpoint: GET /{IGSID}?fields=name,username,is_user_follow_business
        """
        if not igsid or not igsid.strip():
            raise MetaInvalidRequestError("igsid is required")

        result = await graph_request(
            "GET",
            f"{self._base}/{igsid.strip()}",
            params={"fields": "name,username,is_user_follow_business"},
            access_token=self._token,
        )
        raw_follow = result.data.get("is_user_follow_business")
        is_following = raw_follow if isinstance(raw_follow, bool) else None

        return InstagramUserProfile(
            igsid=str(result.data.get("id") or igsid),
            name=result.data.get("name"),
            username=result.data.get("username"),
            is_user_follow_business=is_following,
            usage_percent=result.usage_percent,
        )

    async def _send(self, recipient: dict[str, str], text: str) -> SendResult:
        if not text or not text.strip():
            raise MetaInvalidRequestError("Message text is empty")
        if len(text) > c.MAX_MESSAGE_TEXT_LENGTH:
            raise MetaInvalidRequestError("Message text is too long")
        body: dict[str, Any] = {"recipient": recipient, "message": {"text": text}}
        result = await graph_request(
            "POST",
            f"{self._base}/{self._account_id}/messages",
            json_body=body,
            access_token=self._token,
        )
        return SendResult(
            message_id=result.data.get("message_id"),
            recipient_id=result.data.get("recipient_id"),
            usage_percent=result.usage_percent,
        )

    # Token refresh (Instagram Login only; needs a token >= 24h old)
    async def refresh_token(self) -> TokenRefresh:
        if self._setup is not InstagramLoginSetup.INSTAGRAM_LOGIN:
            raise MetaInvalidRequestError(
                "Only instagram Login tokens can be refreshed"
            )
        result = await graph_request(
            "GET",
            f"{c.INSTAGRAM_GRAPH_BASE_URL}/refresh_access_token",
            params={"grant_type": "ig_refresh_token", "access_token": self._token},
        )
        token = result.data.get("access_token")
        if not token:
            raise MetaApiError("Meta returned no refreshed token")
        expires_in = result.data.get("expires_in")

        try:
            seconds = int(expires_in) if expires_in is not None else 0
        except (TypeError, ValueError):
            seconds = 0
        expires_at = (
            datetime.now(UTC) + timedelta(seconds=seconds) if seconds > 0 else None
        )
        return TokenRefresh(access_token=token, expires_at=expires_at)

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
            method="POST",
            url=f"{self._base}/{comment_id}/replies",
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
            url=f"{self._base}/{self._account_id}/media",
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
