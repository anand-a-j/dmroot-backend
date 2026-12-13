"""
Instagram connect workflow.

start_connect     admin clicks "Connect Instagram": create one-time state, return Meta URL.
complete_connect  Meta redirects the browser back: identity comes ONLY from the
                  server-side state (the callback carries no JWT).
disconnect_with_unsubscribe
                  unsubscribe from Meta first (best effort), then disconnect.

Connection order matters: save first, then subscribe webhooks. If subscribing
fails the account is rolled back to 'disconnected', so nothing is left
half-connected. (Subscribing first would be wrong: if another organization
already owns the account, undoing it would break their subscription.)
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from app.core.config import settings
from app.core.database import get_pool
from app.core.exceptions import (
    ConflictException,
    FeatureNotAllowedException,
    ForbiddenException,
    LoginSetupUnavailable,
    QuotaExceededException,
    SubscriptionRequiredException,
    TokenEncryptionError,
    UnauthorizedException,
)
from app.core.redis import get_redis
from app.core.security import decrypt_token, encrypt_token
from app.integrations.instagram.client import InstagramClient
from app.integrations.instagram.oauth import ConnectionGrant, get_login_strategy
from app.integrations.meta import meta_constants as c
from app.integrations.meta.errors import (
    MetaApiError,
    MetaMissingPermissionsError,
    MetaNoAccountsError,
)
from app.integrations.meta.meta_constants import InstagramLoginSetup
from app.modules.connected_accounts import repository as repo
from app.modules.connected_accounts.providers.instagram import bridge
from app.modules.entitlements.service import entitlement_service

logger = logging.getLogger(__name__)


_STATE_PATTERN = re.compile(r"^[A-Za-z0-9_\-]{20,128}$")


@dataclass(frozen=True, slots=True)
class _StateContext:
    user_id: UUID
    org_id: UUID
    setup: InstagramLoginSetup


@dataclass(frozen=True, slots=True)
class ConnectOutcome:
    status: str  # "success" | "partial" | "error"
    reason: str | None = None
    connected: int = 0
    failed: int = 0


# Start
# ------------------------------------------------------------------
def _resolve_setup(requested: InstagramLoginSetup | None) -> InstagramLoginSetup:
    enabled = settings.enabled_login_setups
    if requested is not None:
        if requested not in enabled:
            raise LoginSetupUnavailable("This login setup is not enabled", 400)
        candidates = [requested]
    else:
        candidates = enabled

    for setup in candidates:
        missing = settings.missing_login_setup_settings(setup)
        if not missing:
            return setup
        # Names of missing env vars go to the log, never to the client.
        logger.error(
            "instagram_login_setup_not_configured",
            extra={"login_setup": setup.value, "missing": missing},
        )
    raise LoginSetupUnavailable("Instagram connection is not configured", 503)


async def start_connect(
    *,
    user_id: UUID | None,
    org_id: UUID | None,
    login_setup: InstagramLoginSetup | None,
) -> str:

    if user_id is None:
        raise UnauthorizedException(
            "A valid user is required to start Instagram OAuth",
        )

    if org_id is None:
        raise ForbiddenException(
            "An organization is required to connect Instagram",
        )

    # Fast-fail quota check before redirecting to Meta (atomic lock runs again on callback).
    current_accounts = await repo.count_live_accounts(
        get_pool(),
        org_id=org_id,
        platform=c.PLATFORM_INSTAGRAM,
    )
    await entitlement_service.check_static_limit(
        org_id,
        bridge.FEATURE_IG_ACCOUNTS,
        current_accounts,
        delta=1,
        raise_on_exceed=True,
    )

    setup = _resolve_setup(login_setup)
    state = secrets.token_urlsafe(32)
    payload = json.dumps({"u": str(user_id), "o": str(org_id), "s": setup.value})
    await get_redis().set(
        name=f"{c.OAUTH_STATE_REDIS_PREFIX}{state}",
        value=payload,
        ex=c.OAUTH_STATE_TTL_SECONDS,
    )
    return get_login_strategy(setup=setup).build_authorize_url(state=state)


# Callback
# -----------------------------------------------------------------------------
async def _consume_state(state: str | None) -> _StateContext | None:
    """Read and delete the state in one step, so it can be used only once."""
    if not state or not _STATE_PATTERN.match(state):
        return None
    raw = await get_redis().getdel(f"{c.OAUTH_STATE_REDIS_PREFIX}{state}")
    if raw is None:
        return None
    try:
        data = json.loads(raw)
        return _StateContext(
            user_id=UUID(data["u"]),
            org_id=UUID(data["o"]),
            setup=InstagramLoginSetup(data["s"]),
        )
    except (ValueError, KeyError, TypeError):
        return None


async def complete_connect(
    *,
    state: str | None,
    code: str | None,
    error: str | None,
) -> ConnectOutcome:
    ctx = await _consume_state(state=state)
    if ctx is None:
        return ConnectOutcome("error", "invaild_state")
    if error or not code:
        reason = "access_denied" if error == "access_denied" else "authorization_failed"
        return ConnectOutcome("error", reason=reason)

    try:
        grants = await get_login_strategy(ctx.setup).complete(code=code)
    except MetaMissingPermissionsError as exc:
        logger.info(
            "instagram_connect_missing_permissions", extra={"missing": exc.missing}
        )
        return ConnectOutcome("error", "missing_permissions")
    except MetaNoAccountsError:
        return ConnectOutcome("error", "no_instagram_accounts")
    except MetaApiError as exc:
        logger.warning("instagram_connect_exchange_failed", extra={"error": str(exc)})
        return ConnectOutcome("error", "exchange_failed")

    connected = failed = 0
    first_failure: str | None = None
    for grant in grants:
        failure = await _connect_one(ctx=ctx, grant=grant)
        if failure is None:
            connected += 1
        else:
            failed += 1
            first_failure = first_failure or failure

    if failed == 0:
        return ConnectOutcome("success", connected=connected)
    if connected > 0:
        return ConnectOutcome("partial", first_failure, connected, failed)
    return ConnectOutcome("error", first_failure, 0, failed)


async def _connect_one(ctx: _StateContext, grant: ConnectionGrant) -> str | None:
    """Connect one Instagram account. Returns a failure reason, or None on success."""
    try:
        account_id = await bridge.store_connected_account(
            org_id=ctx.org_id,
            connected_by_user_id=ctx.user_id,
            grant=grant,
        )
    except ConflictException:
        return "account_in_use"
    except (QuotaExceededException, FeatureNotAllowedException, SubscriptionRequiredException):
        return "account_limit_reached"
    except TokenEncryptionError:
        logger.error("instagram_connect_token_encryption_failed")
        return "store_failed"
    except Exception:
        logger.exception("instagram_connect_store_failed")
        return "store_failed"

    client = InstagramClient(
        access_token=grant.access_token,
        login_setup=grant.login_setup,
        account_id=grant.platform_account_id,
    )
    try:
        await client.subscribe_webhooks()
        await bridge.store_auth_details(
            org_id=ctx.org_id,
            account_id=account_id,
            grant=grant,
        )
    except Exception as exc:
        logger.warning(
            "instagram_connect_subscribe_failed",
            extra={
                "account_id": str(account_id),
                "error": str(exc)
                if isinstance(exc, MetaApiError)
                else type(exc).__name__,
            },
        )
        await _rollback(org_id=ctx.org_id, account_id=account_id)
        return "webhook_subscription_failed"
    # TODO: add audit info logger here
    return None


async def _rollback(org_id: UUID, account_id: UUID) -> None:
    try:
        db = get_pool()
        await repo.force_disconnected(
            db=db,
            account_id=account_id,
            org_id=org_id,
        )
    except Exception:
        logger.error(
            "instagram_connect_rollback_failed", extra={"account_id": str(account_id)}
        )


# Disconnect
# ---------------------------------------------------------------------------
async def disconnect_with_unsubscribe(
    *,
    org_id: UUID,
    account_id: UUID,
):
    """Unsubscribe from Meta (best effort), then run the normal disconnect.

    A Meta failure must not block the disconnect: once the account is
    disconnected, webhooks for it are dropped by the tenant lookup anyway.
    """
    db = get_pool()
    context = await repo.get_token_context(db=db, account_id=account_id, org_id=org_id)
    if context is not None:
        try:
            client = InstagramClient(
                access_token=decrypt_token(context["ciphertext"]),
                login_setup=InstagramLoginSetup(context["auth_flow"]),
                account_id=context["platform_account_id"],
            )
            await client.unsubscribe_webhooks()
        except (MetaApiError, TokenEncryptionError) as exc:
            logger.warning(
                "instagram_unsubscribe_failed",
                extra={"account_id": str(account_id), "error": str(exc)},
            )
    return await repo.force_disconnected(
        db=db,
        org_id=org_id,
        account_id=account_id,
    )
