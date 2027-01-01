"""
Shared 4-shield outbound Instagram DM execution helper:
  1. Runtime Meta Policy Eligibility (7-day Private Reply OR 24h Standard Window).
  2. Contact Opt-Out check.
  3. Per-account Redis Sliding-Window Rate Limiter.
  4. Atomic `ig.dm_sent` Billing Quota (1 unit per outbound DM):
     reserve -> send -> commit / release on definitive failure / retain on timeout!
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from app.core.database import get_pool
from app.core.enum.billing import UsageEventStatus
from app.core.enum.platform import Platform
from app.core.exceptions import (
    FeatureNotAllowedException,
    InvalidStateTransitionException,
    QuotaExceededException,
    SubscriptionRequiredException,
)
from app.core.security import TokenEncryptionError, decrypt_token
from app.integrations.instagram.client import SendResult
from app.integrations.instagram.rate_limiter import get_rate_limiter
from app.integrations.meta.errors import (
    MetaApiError,
    MetaAuthError,
    MetaInvalidRequestError,
    MetaOwnerDisabledError,
    MetaPermissionError,
    MetaRateLimitError,
    MetaTransientError,
    MetaTransportError,
    MetaUserConsentRequiredError,
    MetaWindowClosedError,
)
from app.integrations.meta.meta_constants import InstagramLoginSetup
from app.modules.automations.capabilities import platform_policy_registry
from app.modules.automations.engine.actions import (
    ActionExecutionContext,
    ActionOutcomeStatus,
    ActionResult,
)
from app.modules.connected_accounts import repository as accounts_repo
from app.modules.contacts import repository as contacts_repo
from app.modules.entitlements.service import entitlement_service

logger = logging.getLogger(__name__)

FEATURE_IG_DM_SENT = "ig.dm_sent"

_DEFINITIVE_META_ERRORS = (
    MetaPermissionError,
    MetaWindowClosedError,
    MetaOwnerDisabledError,
    MetaInvalidRequestError,
    MetaUserConsentRequiredError,
)


async def execute_metered_instagram_dm(
    *,
    ctx: ActionExecutionContext,
    action_type: str,
    event_context: dict[str, Any],
    is_private_reply: bool,
    client_factory: Callable[..., Any],
    send_fn: Callable[[Any], Awaitable[SendResult]],
    extra_metadata: dict[str, Any] | None = None,
    state_updates_builder: Callable[[SendResult], dict[str, Any]] | None = None,
) -> ActionResult:
    account = ctx.trigger_context.account
    db = get_pool()

    # 1. Runtime Meta Policy & Window Eligibility Check
    policy = platform_policy_registry.get(Platform.INSTAGRAM.value)
    eligibility = policy.evaluate_action_eligibility(
        account,
        action_type=action_type,
        event_context=event_context,
    )
    if not eligibility.is_eligible:
        first = eligibility.reasons[0]
        return ActionResult(
            status=ActionOutcomeStatus.FAILED_PERMANENT,
            error_code=first.code,
            error_message=first.message,
        )

    # 2. Respect Contact Opt-Out
    recipient_igsid = event_context.get("recipient_igsid")
    if recipient_igsid:
        opted_out = await contacts_repo.is_contact_opted_out(
            db,
            org_id=ctx.org_id,
            connected_account_id=account.account_id,
            external_user_id=str(recipient_igsid),
        )
        if opted_out:
            return ActionResult(
                status=ActionOutcomeStatus.SKIPPED,
                error_code="CONTACT_OPTED_OUT",
                error_message="Recipient previously opted out of automated messages",
            )

    # 3. Redis Sliding-Window Rate Limit Check BEFORE reserving billing quota
    limiter = get_rate_limiter()
    wait_seconds = (
        await limiter.acquire_private_reply(account.platform_account_id)
        if is_private_reply
        else await limiter.acquire_message(account.platform_account_id)
    )
    if wait_seconds > 0:
        return ActionResult(
            status=ActionOutcomeStatus.FAILED_RETRYABLE,
            retry_after_seconds=wait_seconds,
            error_code="RATE_LIMITED_LOCAL",
            error_message="Deferred due to Instagram per-account rate limit",
        )

    # 4. Load & decrypt access token strictly in memory
    token_ctx = await accounts_repo.get_token_context(
        db,
        org_id=ctx.org_id,
        account_id=account.account_id,
    )
    if token_ctx is None:
        return ActionResult(
            status=ActionOutcomeStatus.FAILED_PERMANENT,
            error_code="ACCOUNT_NOT_ACTIVE",
            error_message="Connected Instagram account is not active",
        )

    try:
        access_token = decrypt_token(token_ctx["ciphertext"])
    except TokenEncryptionError:
        return ActionResult(
            status=ActionOutcomeStatus.FAILED_PERMANENT,
            error_code="TOKEN_DECRYPTION_FAILED",
            error_message="Stored credentials could not be decrypted",
        )

    # 5. Atomic Billing Quota Reservation (1 `ig.dm_sent` per outbound DM)
    try:
        reservation = await entitlement_service.reserve_usage(
            org_id=ctx.org_id,
            feature_code=FEATURE_IG_DM_SENT,
            amount=1,
            idempotency_key=f"ig_dm:{ctx.step_idempotency_key}",
        )
    except (
        QuotaExceededException,
        SubscriptionRequiredException,
        FeatureNotAllowedException,
        InvalidStateTransitionException,
    ) as exc:
        return ActionResult(
            status=ActionOutcomeStatus.FAILED_PERMANENT,
            error_code=exc.code,
            error_message=exc.message,
        )

    if reservation.reused and reservation.status is UsageEventStatus.COMMITTED:
        return ActionResult(
            status=ActionOutcomeStatus.SUCCEEDED,
            provider_reference_id=reservation.external_reference_id,
            usage_reservation_id=reservation.reservation_id,
            metadata={"reused_committed_reservation": True, **(extra_metadata or {})},
        )
    if reservation.reused and reservation.status is UsageEventStatus.RELEASED:
        return ActionResult(
            status=ActionOutcomeStatus.FAILED_PERMANENT,
            usage_reservation_id=reservation.reservation_id,
            error_code="RESERVATION_ALREADY_RELEASED",
            error_message="Cannot reuse a released DM usage reservation",
        )

    client = client_factory(
        access_token=access_token,
        login_setup=InstagramLoginSetup(token_ctx["auth_flow"]),
        account_id=token_ctx["platform_account_id"],
    )

    # 6. Execute Meta API call & classify outcome honestly
    try:
        send_result = await send_fn(client)
    except MetaAuthError as exc:
        await accounts_repo.mark_expired(
            db, org_id=ctx.org_id, account_id=account.account_id
        )
        await entitlement_service.release_usage(
            reservation.reservation_id,
            f"release:{reservation.reservation_id}",
            org_id=ctx.org_id,
        )
        return ActionResult(
            status=ActionOutcomeStatus.FAILED_PERMANENT,
            usage_reservation_id=reservation.reservation_id,
            error_code="META_AUTH_EXPIRED",
            error_message=str(exc),
        )
    except MetaRateLimitError as exc:
        await entitlement_service.release_usage(
            reservation.reservation_id,
            f"release:{reservation.reservation_id}",
            org_id=ctx.org_id,
        )
        return ActionResult(
            status=ActionOutcomeStatus.FAILED_RETRYABLE,
            usage_reservation_id=reservation.reservation_id,
            retry_after_seconds=exc.retry_after or 60.0,
            error_code="META_RATE_LIMITED",
            error_message=str(exc),
        )
    except _DEFINITIVE_META_ERRORS as exc:
        await entitlement_service.release_usage(
            reservation.reservation_id,
            f"release:{reservation.reservation_id}",
            org_id=ctx.org_id,
        )
        return ActionResult(
            status=ActionOutcomeStatus.FAILED_PERMANENT,
            usage_reservation_id=reservation.reservation_id,
            error_code=type(exc).__name__.upper(),
            error_message=str(exc),
        )
    except (MetaTransportError, MetaTransientError) as exc:
        logger.warning(
            "ig_dm_uncertain_outcome_reservation_retained",
            extra={
                "org_id": str(ctx.org_id),
                "execution_id": str(ctx.execution_id),
                "step_id": ctx.step_id,
                "reservation_id": str(reservation.reservation_id),
                "error": type(exc).__name__,
            },
        )
        return ActionResult(
            status=ActionOutcomeStatus.NEEDS_ATTENTION,
            usage_reservation_id=reservation.reservation_id,
            error_code="UNCERTAIN_DELIVERY",
            error_message=str(exc),
        )
    except MetaApiError as exc:
        await entitlement_service.release_usage(
            reservation.reservation_id,
            f"release:{reservation.reservation_id}",
            org_id=ctx.org_id,
        )
        return ActionResult(
            status=ActionOutcomeStatus.FAILED_PERMANENT,
            usage_reservation_id=reservation.reservation_id,
            error_code="META_API_ERROR",
            error_message=str(exc),
        )
    except Exception as exc:
        logger.exception(
            "ig_dm_unexpected_error_reservation_retained",
            extra={
                "org_id": str(ctx.org_id),
                "execution_id": str(ctx.execution_id),
                "step_id": ctx.step_id,
            },
        )
        return ActionResult(
            status=ActionOutcomeStatus.NEEDS_ATTENTION,
            usage_reservation_id=reservation.reservation_id,
            error_code="UNCERTAIN_DELIVERY",
            error_message=type(exc).__name__,
        )

    # 7. Confirmed acceptance by Meta -> commit 1 DM usage & report usage %
    await entitlement_service.commit_usage(
        reservation.reservation_id,
        f"commit:{reservation.reservation_id}",
        org_id=ctx.org_id,
        external_reference_id=send_result.message_id,
    )
    await limiter.report_usage(account.platform_account_id, send_result.usage_percent)

    state_updates = (
        state_updates_builder(send_result) if state_updates_builder else {}
    )
    meta = dict(extra_metadata or {})
    if send_result.recipient_id:
        meta["recipient_id"] = send_result.recipient_id

    return ActionResult(
        status=ActionOutcomeStatus.SUCCEEDED,
        provider_reference_id=send_result.message_id,
        usage_reservation_id=reservation.reservation_id,
        metadata=meta,
        state_updates=state_updates,
    )
