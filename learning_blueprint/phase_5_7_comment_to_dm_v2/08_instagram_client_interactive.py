"""
===============================================================================
PHASE 5.7B — STEP 8: INTERACTIVE INSTAGRAM CLIENT EXTENSIONS
===============================================================================

WHERE TO ADD:
    Merge the dataclasses and methods below into `app/integrations/instagram/client.py`
    (keeping all existing methods: `subscribe_webhooks`, `unsubscribe_webhooks`,
    `send_private_reply`, `send_message`, `refresh_token`, `reply_to_comment`,
    `list_media`, `get_comment` untouched!).

WHAT THIS CODE DOES:
    Adds 5 Meta-compliant interactive messaging & profile methods to `InstagramClient`:
      1. `InstagramButton` (validates `postback` & `web_url` buttons strictly against
         Meta's 20-char title cap & 1,000-char payload cap BEFORE sending!).
      2. `InstagramQuickReply` (validates 20-char title & 1,000-char payload).
      3. `send_private_reply_with_buttons(comment_id, text, buttons)` &
         `send_private_reply_with_quick_replies(comment_id, text, quick_replies)`
         -> Used by the interactive **Opening DM**!
      4. `send_button_template(recipient_id, text, buttons)` &
         `send_quick_replies(recipient_id, text, quick_replies)`
         -> Used by **Follow Prompt DM**, **Send Link DM**, and **Follow-up DM**!
      5. `get_user_profile(igsid)` -> Calls `GET /{igsid}?fields=name,username,is_user_follow_business`
         to officially verify follow status AFTER user messaging consent!

WHY IT EXISTS:
    All Meta Graph payload shapes and validation stay 100% encapsulated inside
    `app/integrations/instagram/client.py` — the automation engine never touches
    raw Meta JSON!
===============================================================================
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from app.integrations.meta import meta_constants as c
from app.integrations.meta.errors import MetaInvalidRequestError
from app.integrations.meta.http import graph_request

# Reference defaults if constants haven't been added to meta_constants.py yet:
_MAX_BTN_TITLE = getattr(c, "MAX_BUTTON_TITLE_LENGTH", 20)
_MAX_TEMPLATE_BUTTONS = getattr(c, "MAX_TEMPLATE_BUTTONS", 3)
_MAX_QUICK_REPLIES = getattr(c, "MAX_QUICK_REPLIES", 13)
_MAX_PAYLOAD_LEN = getattr(c, "MAX_POSTBACK_PAYLOAD_LENGTH", 1000)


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
        if len(title) > _MAX_BTN_TITLE:
            raise MetaInvalidRequestError(
                f"Button title exceeds Meta's {_MAX_BTN_TITLE}-character limit"
            )

        if self.type == "postback":
            if not self.payload or not self.payload.strip():
                raise MetaInvalidRequestError("Postback button requires a payload")
            if len(self.payload) > _MAX_PAYLOAD_LEN:
                raise MetaInvalidRequestError(
                    f"Postback payload exceeds Meta's {_MAX_PAYLOAD_LEN}-character limit"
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
        if not title or len(title) > _MAX_BTN_TITLE:
            raise MetaInvalidRequestError(
                f"Quick reply title must be 1..{_MAX_BTN_TITLE} characters"
            )
        if not self.payload or len(self.payload) > _MAX_PAYLOAD_LEN:
            raise MetaInvalidRequestError(
                f"Quick reply payload must be 1..{_MAX_PAYLOAD_LEN} characters"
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


# =============================================================================
# METHODS TO ADD INSIDE `class InstagramClient` IN `app/integrations/instagram/client.py`
# =============================================================================

class InstagramClientPhase57Mixin:
    """
    Copy these methods directly onto `class InstagramClient` in
    `app/integrations/instagram/client.py`.
    """

    _base: str
    _account_id: str
    _token: str

    async def send_private_reply_with_buttons(
        self,
        *,
        comment_id: str,
        text: str,
        buttons: Sequence[InstagramButton],
    ):
        """
        Send an interactive Opening DM linked to a comment via Button Template.
        Official endpoint: POST /{ig-id}/messages with recipient.comment_id.
        Subject to Meta's 1-private-reply-per-comment & 7-day rules!
        """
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
    ):
        """
        Send an Opening DM linked to a comment with Quick Replies.
        NOTE: Quick replies do not render on Instagram Desktop web; prefer
        `send_private_reply_with_buttons` unless configured as fallback.
        """
        return await self._send_quick_replies_raw(
            recipient={"comment_id": comment_id},
            text=text,
            quick_replies=quick_replies,
        )

    async def send_button_template(
        self,
        *,
        recipient_id: str,
        text: str,
        buttons: Sequence[InstagramButton],
    ):
        """
        Send a Button Template DM (up to 3 `postback`/`web_url` buttons) inside
        an open 24-hour Standard Messaging Window.
        """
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
    ):
        """Send text with up to 13 Quick Replies inside an open 24-hour window."""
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
    ):
        from app.integrations.instagram.client import SendResult

        cleaned = text.strip()
        if not cleaned:
            raise MetaInvalidRequestError("Button template text is empty")
        if len(cleaned) > c.MAX_MESSAGE_TEXT_LENGTH:
            raise MetaInvalidRequestError("Button template text exceeds max length")
        if not buttons or len(buttons) > _MAX_TEMPLATE_BUTTONS:
            raise MetaInvalidRequestError(
                f"Button template requires 1 to {_MAX_TEMPLATE_BUTTONS} buttons"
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
    ):
        from app.integrations.instagram.client import SendResult

        cleaned = text.strip()
        if not cleaned:
            raise MetaInvalidRequestError("Message text is empty")
        if len(cleaned) > c.MAX_MESSAGE_TEXT_LENGTH:
            raise MetaInvalidRequestError("Message text exceeds max length")
        if not quick_replies or len(quick_replies) > _MAX_QUICK_REPLIES:
            raise MetaInvalidRequestError(
                f"Quick replies require 1 to {_MAX_QUICK_REPLIES} items"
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

        META POLICY NOTE:
        - Requires user messaging consent (e.g., user clicked Opening DM button
          or sent a DM). Calling without consent returns Meta Error Code 230
          (`MetaUserConsentRequiredError`).
        - `is_user_follow_business` may occasionally be omitted (`None`) if Meta
          cannot disclose follow status for a restricted account -> callers must
          handle `None` gracefully without faking `True`!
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
