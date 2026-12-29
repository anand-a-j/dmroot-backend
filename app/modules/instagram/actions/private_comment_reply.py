"""
WHAT THIS CODE DOES:
    Implements `PrivateCommentReplyAction(ActionHandler)` for
    `instagram.private_comment_reply` — combining ALL 4 production safety layers:
      1. Meta Policy Eligibility: enforces 7-day Private Reply window & scopes
         BEFORE reserving billing quota or calling Meta.
      2. Rate Limiter: enforces 750/hr (90% headroom = 675/hr) sliding window
         BEFORE reserving billing quota (defers via Celery retry if throttled!).
      3. Atomic Billing Quota (`ig.dm_sent`):
         - `reserve_usage(org_id, "ig.dm_sent", 1, idempotency_key)`
         - If already `COMMITTED` on a previous attempt -> idempotent SUCCEEDED!
         - Confirmed Meta send -> `commit_usage(reservation_id, message_id)`
         - Definitive Meta failure or 429 -> `release_usage(reservation_id)`
         - Uncertain timeout / 5xx -> **RETAIN reservation** + `NEEDS_ATTENTION`!
      4. Token Revocation Protection:
         - `MetaAuthError` (code 190) marks `connected_accounts.status = 'expired'`
           immediately AND releases the billing reservation!

WHY IT EXISTS:
    Guarantees DMRoot NEVER over-bills failed sends, NEVER leaks free DMs under
    concurrent workers, NEVER violates Meta's 7-day / 1-reply rules, and NEVER
    blindly double-DMs users after a network timeout!
"""

from __future__ import annotations

import logging
from collections.abc import Callable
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
from app.integrations.instagram.client import InstagramClient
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
    MetaWindowClosedError,
)
from app.integrations.meta.meta_constants import (
    MAX_MESSAGE_TEXT_LENGTH,
    InstagramLoginSetup,
)
from app.modules.automations.capabilities import platform_policy_registry
from app.modules.automations.engine.actions import (
    ActionExecutionContext,
    ActionHandler,
    ActionOutcomeStatus,
    ActionResult,
)
from app.modules.connected_accounts import repository as accounts_repo
from app.modules.entitlements.service import entitlement_service
from app.modules.instagram.actions.public_comment_reply import (
    render_safe_instagram_text,
)
from app.modules.instagram.capabilities import CAP_IG_COMMENTS_PRIVATE_REPLY

logger = logging.getLogger(__name__)

FEATURE_IG_DM_SENT = "ig.dm_sent"

_DEFINITIVE_META_ERRORS = (
    MetaPermissionError,
    MetaWindowClosedError,
    MetaOwnerDisabledError,
    MetaInvalidRequestError,
)


def _compose_private_reply_text(
    step_config: dict[str, Any],
    *,
    commenter_username: str | None,
) -> str:
    """Assemble safe Private Reply body from text + optional CTA + optional HTTPS link."""
    parts: list[str] = []
    base = render_safe_instagram_text(
        str(step_config.get("text") or ""),
        commenter_username=commenter_username,
    )
    if base:
        parts.append(base)

    cta = step_config.get("follow_cta_text")
    if cta and str(cta).strip():
        parts.append(str(cta).strip())

    link = step_config.get("optional_link_url")
    if link and str(link).strip():
        parts.append(str(link).strip())

    return "\n\n".join(parts)[:MAX_MESSAGE_TEXT_LENGTH]


class PrivateCommentReplyAction(ActionHandler):
    action_type = "instagram.private_comment_reply"
    platform = Platform.INSTAGRAM.value
    required_capabilities = (CAP_IG_COMMENTS_PRIVATE_REPLY,)

    def __init__(
        self,
        *,
        client_factory: Callable[..., Any] = InstagramClient,
    ) -> None:
        self._client_factory = client_factory

    async def execute(self, ctx: ActionExecutionContext) -> ActionResult:
        event = ctx.trigger_context.event
        account = ctx.trigger_context.account
        comment_id = event.external_event_id

        # 1. Runtime Meta policy check (7-day Private Reply window, scopes, token expiry)
        policy = platform_policy_registry.get(self.platform)
        eligibility = policy.evaluate_action_eligibility(
            account,
            action_type=self.action_type,
            event_context={
                "comment_id": comment_id,
                "occurred_at": event.occurred_at,
            },
        )
        if not eligibility.is_eligible:
            first = eligibility.reasons[0]
            return ActionResult(
                status=ActionOutcomeStatus.FAILED_PERMANENT,
                error_code=first.code,
                error_message=first.message,
            )

        message_text = _compose_private_reply_text(
            ctx.step_config,
            commenter_username=event.sender_username,
        )
        if not message_text:
            return ActionResult(
                status=ActionOutcomeStatus.FAILED_PERMANENT,
                error_code="EMPTY_PRIVATE_REPLY",
                error_message="Private reply message text is empty",
            )

        # 2. Check per-account rate limit BEFORE reserving billing quota
        limiter = get_rate_limiter()
        wait_seconds = await limiter.acquire_private_reply(account.platform_account_id)
        if wait_seconds > 0:
            return ActionResult(
                status=ActionOutcomeStatus.FAILED_RETRYABLE,
                retry_after_seconds=wait_seconds,
                error_code="RATE_LIMITED_LOCAL",
                error_message="Deferred due to Instagram 750/hr private reply rate limit",
            )

        # 3. Verify token exists BEFORE reserving billing quota
        db = get_pool()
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

        # 4. Atomic billing quota reservation (`ig.dm_sent`)
        try:
            reservation = await entitlement_service.reserve_usage(
                org_id=ctx.org_id,
                feature_code=FEATURE_IG_DM_SENT,
                amount=1,
                idempotency_key=f"ig_pr:{ctx.step_idempotency_key}",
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
                metadata={"reused_committed_reservation": True},
            )

        if reservation.reused and reservation.status is UsageEventStatus.RELEASED:
            return ActionResult(
                status=ActionOutcomeStatus.FAILED_PERMANENT,
                usage_reservation_id=reservation.reservation_id,
                error_code="RESERVATION_ALREADY_RELEASED",
                error_message="Cannot reuse a previously released DM usage reservation",
            )

        # 5. Attempt Meta Private Reply API call
        client = self._client_factory(
            access_token=access_token,
            login_setup=InstagramLoginSetup(token_ctx["auth_flow"]),
            account_id=token_ctx["platform_account_id"],
        )

        try:
            send_result = await client.send_private_reply(
                comment_id=comment_id,
                text=message_text,
            )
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
            # UNCERTAIN DELIVERY: Meta may have sent the DM before timeout/5xx!
            # NEVER release reservation and NEVER blindly retry!
            logger.warning(
                "ig_private_reply_uncertain_outcome_reservation_retained",
                extra={
                    "org_id": str(ctx.org_id),
                    "execution_id": str(ctx.execution_id),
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
            # Unexpected transport/runtime exception -> conservative retain!
            logger.exception(
                "ig_private_reply_unexpected_error_reservation_retained",
                extra={
                    "org_id": str(ctx.org_id),
                    "execution_id": str(ctx.execution_id),
                    "reservation_id": str(reservation.reservation_id),
                },
            )
            return ActionResult(
                status=ActionOutcomeStatus.NEEDS_ATTENTION,
                usage_reservation_id=reservation.reservation_id,
                error_code="UNCERTAIN_DELIVERY",
                error_message=type(exc).__name__,
            )

        # 6. Confirmed acceptance by Meta -> commit billing usage & report usage %!
        await entitlement_service.commit_usage(
            reservation.reservation_id,
            f"commit:{reservation.reservation_id}",
            org_id=ctx.org_id,
            external_reference_id=send_result.message_id,
        )
        await limiter.report_usage(
            account.platform_account_id, send_result.usage_percent
        )

        return ActionResult(
            status=ActionOutcomeStatus.SUCCEEDED,
            provider_reference_id=send_result.message_id,
            usage_reservation_id=reservation.reservation_id,
            metadata={"recipient_id": send_result.recipient_id}
            if send_result.recipient_id
            else {},
        )
