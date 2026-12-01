"""Instagram API client for one connected account.

Create one per operation with the already-decrypted token and drop it
afterwards; the token is kept only in memory and never appears in ``repr``.

This client does NOT rate-limit. Callers ask the limiter first
(app/integrations/instagram/rate_limiter.py), and report Meta's usage back via
``SendResult.usage_percent``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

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
        return f"InstagramClient(account_id={self._account_id!r}, setup={self._setup.value!r})"

    @property
    def _base(self) -> str:
        host = (
            c.INSTAGRAM_GRAPH_BASE_URL
            if self._setup is InstagramLoginSetup.INSTAGRAM_LOGIN
            else c.FACEBOOK_GRAPH_BASE_URL
        )
        return f"{host}/{settings.meta_api_version}"

    # ------------------------------------------------------------------ #
    # Webhook subscription (per account; fields cannot be chosen per account
    # in the dashboard, so this is what makes Meta send us this account's events)
    # ------------------------------------------------------------------ #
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

    # ------------------------------------------------------------------ #
    # Messaging
    # ------------------------------------------------------------------ #
    async def send_private_reply(self, *, comment_id: str, text: str) -> SendResult:
        """Reply to a comment by DM. One per comment, within 7 days of it."""
        return await self._send({"comment_id": comment_id}, text)

    async def send_message(self, *, recipient_id: str, text: str) -> SendResult:
        """Message a user inside the 24-hour window after their last message."""
        return await self._send({"id": recipient_id}, text)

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

    # ------------------------------------------------------------------ #
    # Token refresh (Instagram Login only; needs a token >= 24h old)
    # ------------------------------------------------------------------ #
    async def refresh_token(self) -> TokenRefresh:
        if self._setup is not InstagramLoginSetup.INSTAGRAM_LOGIN:
            raise MetaInvalidRequestError("Only Instagram Login tokens can be refreshed")
        result = await graph_request(
            "GET",
            f"{c.INSTAGRAM_GRAPH_BASE_URL}/refresh_access_token",
            params={"grant_type": "ig_refresh_token", "access_token": self._token},
        )
        token = result.data.get("access_token")
        if not token:
            raise MetaApiError("Meta returned no refreshed token")
        try:
            seconds = int(result.data.get("expires_in"))
        except (TypeError, ValueError):
            seconds = 0
        expires_at = (
            datetime.now(timezone.utc) + timedelta(seconds=seconds) if seconds > 0 else None
        )
        return TokenRefresh(access_token=token, expires_at=expires_at)


















│   ├── connected_accounts/
│   │   ├── __init__.py
│   │   ├── policies.py
│   │   ├── repository.py
│   │   ├── router.py
│   │   ├── schema.py
│   │   ├── service.py
│   │   │
│   │   └── providers/
│   │       └── instagram/
│   │           ├── oauth_service.py
│   │           └── token_service.py



docker compose up -d
uvicorn app.main:app --reload

stop the server
