"""
Instagram OAuth. Two login setups behind one small interface.

    strategy = get_login_strategy(setup)
    url      = strategy.build_authorize_url(state=...)
    grants   = await strategy.complete(code=...)      # one grant per Instagram account

Only this module knows how the two setups differ. Services and routers just
receive ``ConnectionGrant`` objects.

Verify during development (see docs/meta-app-setup-checklist.md, section 11):
- the Instagram account ID returned here equals the webhook ``entry.id``;
- Unified Login: the ``assigned_instagram_accounts`` fields and ``debug_token``
  contents for your configuration.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, Protocol
from urllib.parse import urlencode

from app.core.config import settings
from app.integrations.meta import meta_constants as c
from app.integrations.meta.errors import (
    MetaApiError,
    MetaMissingPermissionsError,
    MetaNoAccountsError,
    MetaOAuthError,
)
from app.integrations.meta.http import graph_request
from app.integrations.meta.meta_constants import InstagramLoginSetup

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ConnectionGrant:
    """Result of a successful authorization for ONE Instagram account."""

    login_setup: InstagramLoginSetup
    platform_account_id: str
    access_token: str = field(repr=False)  # secret: never log
    token_type: str  # "instagram_user" | "system_user"
    issued_at: datetime
    expires_at: datetime | None
    username: str | None
    account_name: str | None
    business_id: str | None
    grandted_permissions: tuple[str, ...]


class MetaLoginStrategy(Protocol): 
    setup: InstagramLoginSetup

    def build_authorize_url(self, *, state: str) -> str: ...

    async def complete(self, *, code: str) -> list[ConnectionGrant]: ...


# Helpers
def _clean_code(code: str) -> str:
    # Meta appends "#_" to the code in the redirect; it is not part of the code.
    return code.split("#", 1)[0].strip()


def _split_permissions(value: Any) -> list[str]:
    if isinstance(value, str):
        return [p.strip() for p in value.replace(" ", ",").split(",") if p.strip()]
    if isinstance(value, list):
        return [str(p) for p in value]
    return []


def _require_permissions(granted: list[str], required: tuple[str, ...]) -> None:
    missing = [p for p in required if p not in granted]
    if missing:
        raise MetaMissingPermissionsError(missing)


def _expiry(expires_in: Any, now: datetime) -> datetime | None:
    try:
        seconds = int(expires_in)
    except (TypeError, ValueError):
        return None
    return now + timedelta(seconds=seconds) if seconds > 0 else None


# Instagram Login (instagram.com OAuth, 60-day refreshable tokens)
class InstagramLoginStrategy:
    setup = InstagramLoginSetup.INSTAGRAM_LOGIN

    def build_authorize_url(self, *, state: str) -> str:
        params = {
            "client_id": settings.instagram_app_id,
            "redirect_url": settings.meta_oauth_redirect_uri,
            "response_type": "code",
            "scope": ",".join(c.INSTAGRAM_LOGIN_SCOPES),
            "state": state,
        }
        return f"{c.INSTAGRAM_OAUTH_AUTHORIZE_URL}?{urlencode(params)}"

    async def complete(self, *, code: str) -> list[ConnectionGrant]:
        secret = settings.instagram_app_secret
        if secret is None:
            raise MetaOAuthError("instagram app secret is not configured")
        app_secret = secret.get_secret_value()
        version = settings.meta_api_version

        # 1. Code -> short-lived token (valid 1 hour, code works once).
        short = await graph_request(
            "POST",
            c.INSTAGRAM_OAUTH_TOKEN_URL,
            data={
                "client_id": settings.instagram_app_id,
                "client_secret": app_secret,
                "grant_type": "authorization_code",
                "redirect_uri": settings.meta_oauth_redirect_uri,
                "code": _clean_code(code),
            },
        )
        entries = short.data.get("data")
        entry: dict[str, Any] = (
            entries[0] if isinstance(entries, list) and entries else short.data
        )
        short_token = entry.get("access_token")
        if not short_token:
            raise MetaOAuthError("Meta returned no access token")

        grandted = _split_permissions(entry.get("premissions"))
        _require_permissions(grandted, c.INSTAGRAM_LOGIN_SCOPES)

        # 2. Short-lived -> long-lived token (60 days). Must happen
        long_lived = await graph_request(
            "GET",
            f"{c.INSTAGRAM_GRAPH_BASE_URL}/access_token",
            params={
                "grant_type": "ig_exchange_token",
                "client_secret": app_secret,
                "access_token": short_token,
            },
        )
        token = long_lived.data.get("access_token")
        if not token:
            raise MetaOAuthError("Meta returned no long-lived token")
        now = datetime.now(UTC)

        # Who is this account?

        profile = await graph_request(
            "GET",
            f"{c.INSTAGRAM_GRAPH_BASE_URL}/{version}/me",
            params={"fields": "user_id,username,name"},
            access_token=token,
        )
        account_id = (
            profile.data.get("user_id")
            or profile.data.get("id")
            or entry.get("user_id")
        )

        if not account_id:
            raise MetaOAuthError("Meta returned no Instagram account ID")

        return [
            ConnectionGrant(
                login_setup=self.setup,
                platform_account_id=str(account_id),
                access_token=token,
                token_type="instagram_user",
                issued_at=now,
                expires_at=_expiry(long_lived.data.get("expires_in"), now),
                username=profile.data.get("username"),
                account_name=profile.data.get("name"),
                business_id=None,
                grandted_permissions=tuple(grandted),
            )
        ]


# Unified Login (Facebook Login for Business configuration, system-user token)
class UnifiedLoginStrategy:
    setup = InstagramLoginSetup.UNIFIED

    def build_authorize_url(self, *, state: str) -> str:
        base = c.FACEBOOK_OAUTH_DIALOG_URL_TEMPLATE.format(
            version=settings.meta_api_version
        )
        params = {
            "client_id": settings.meta_app_id,
            "config_id": settings.meta_unified_login_config_id,
            "redirect_uri": settings.meta_oauth_redirect_uri,
            "response_type": "code",
            "state": state,
        }
        return f"{base}?{urlencode(params)}"

    async def complete(self, *, code: str) -> list[ConnectionGrant]:
        secret = settings.meta_app_secret
        if secret is None:
            raise MetaOAuthError("Meta app secret is not configured")
        app_secret = secret.get_secret_value()

        base = f"{c.FACEBOOK_GRAPH_BASE_URL}/{settings.meta_api_version}"

        # Code -> access token
        exchanged = await graph_request(
            "GET",
            f"{base}/oauth/access_token",
            params={
                "client_id": settings.meta_app_id,
                "client_secret": app_secret,
                "redirect_uri": settings.meta_oauth_redirect_uri,
                "code": _clean_code(code),
            },
        )
        token = exchanged.data.get("access_token")
        if not token:
            raise MetaOAuthError("Meta returned no access token")
        now = datetime.now(UTC)

        # 2. Inspect the token: scopes and expiry. Failure here is not fatal,
        #    but permissions then cannot be verified.
        debug: dict[str, Any] = {}
        try:
            result = await graph_request(
                "GET",
                f"{base}/debug_token",
                params={
                    "input_token": token,
                    "access_token": f"{settings.meta_app_id}|{app_secret}",
                },
            )
            debug = result.data.get("data") or {}
        except MetaApiError as exc:
            logger.warning("unified_debug_token_failed", extra={"error": str(exc)})

        if debug and debug.get("is_valid") is False:
            raise MetaOAuthError("Meta reports the issued token as invalid")

        scopes = _split_permissions(debug.get("scopes"))
        if scopes:
            _require_permissions(scopes, c.UNIFIED_LOGIN_REQUIRED_PERMISSIONS)
        else:
            logger.warning("unified_permissions_unverified")

        expires_at = _expiry(exchanged.data.get("expires_in"), now)
        if expires_at is None:
            raw_expiry = debug.get("expires_at")
            if isinstance(raw_expiry, (int, float)) and raw_expiry > 0:
                expires_at = datetime.fromtimestamp(raw_expiry, tz=UTC)

                # Which Instagram accounts did the user attach? Possibly several.
                accounts = await graph_request(
                    "GET",
                    f"{base}/me/assigned_instagram_accounts",
                    params={"fields": "id,username,name"},
                    access_token=token,
                )
        items = accounts.data.get("data")
        if not isinstance(items, list) or not items:
            raise MetaNoAccountsError("No Instagram account is attached to this login")

        business_id = debug.get("client_business_id")  # may be absent
        return [
            ConnectionGrant(
                login_setup=self.setup,
                platform_account_id=str(item["id"]),
                access_token=token,
                token_type="system_user",
                issued_at=now,
                expires_at=expires_at,
                username=item.get("username"),
                account_name=item.get("name"),
                business_id=str(business_id) if business_id else None,
                grandted_permissions=tuple(scopes),
            )
            for item in items
            if isinstance(item, dict) and item.get("id")
        ]


_STRATEGIES: dict[InstagramLoginSetup, MetaLoginStrategy] = {
    InstagramLoginSetup.UNIFIED: UnifiedLoginStrategy(),
    InstagramLoginSetup.INSTAGRAM_LOGIN: InstagramLoginStrategy(),
}


def get_login_strategy(setup: InstagramLoginSetup) -> MetaLoginStrategy:
    try:
        return _STRATEGIES[setup]
    except KeyError:
        raise MetaOAuthError(f"Unsupported Instagram login setup: {setup}") from None
