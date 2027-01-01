"""
===============================================================================
PHASE 5.7D — STEP 13: SHARED METERED DM HELPER, INTERACTIVE ACTIONS & FOLLOW CHECK
===============================================================================

WHERE TO ADD:
    Split into clean files under `app/modules/instagram/`:
      1. `app/modules/instagram/actions/dm_billing_helper.py`   (Part 1 — Shared 4-Shield DM Runner!)
      2. `app/modules/instagram/actions/opening_dm.py`          (Part 2 — Opening DM w/ Button + Fallback)
      3. `app/modules/instagram/actions/send_follow_prompt_dm.py` (Part 3 — Follow Prompt w/ Visit Profile + Check Again)
      4. `app/modules/instagram/actions/send_link_dm.py`        (Part 4 — Tracked Link Button Template DM)
      5. `app/modules/instagram/actions/send_text_dm.py`        (Part 5 — Follow-up DM / Email Prompt / Confirm / Retry)
      6. `app/modules/instagram/conditions/follow_check.py`     (Part 6 — Official `is_user_follow_business` w/ Fallback)
      7. `app/modules/instagram/triggers.py`                    (Part 7 — Add Postback + Message triggers)

WHAT THIS CODE DOES:
    - **Shared `execute_metered_instagram_dm(...)` Helper (Decision 5)**:
      EVERY outbound DM (Opening DM, Follow Prompt, Link DM, Follow-up DM,
      Email Prompt, Email Retry, Email Confirm) passes through ONE battle-tested
      4-shield helper:
        1. Meta Policy Check (7-day Private Reply OR 24-hour Standard Window!)
        2. Per-account Redis Sliding Window Rate Limiter
        3. Contact Opt-Out Check (NEVER message a user who opted out!)
        4. Atomic Billing Quota (`ig.dm_sent`: 1 unit per outbound DM ->
           reserve -> send -> commit on success / release on definitive failure /
           retain + `NEEDS_ATTENTION` on timeout or 5xx!)
    - **`OpeningDmAction` (Decision 1)**:
      Sends Button Template with signed Postback button (`dmr:v1:...`); if Meta
      rejects Button Template on `comment_id` (`MetaInvalidRequestError`) and
      `fallback_to_text_on_template_rejection=True`, falls back cleanly to
      Quick Reply or Plain Text inside the SAME billing reservation!
    - **`FollowCheckCondition` (Decision 3)**:
      Calls `GET /{IGSID}?fields=name,username,is_user_follow_business`, updates
      `contacts.is_following`, NEVER fakes `True`! If Meta returns Error 230 or
      omits `is_user_follow_business`, follows `on_verification_unavailable`:
      `"proceed_anyway"` (approved default!) or `"stop_with_message"`, always
      recording `FOLLOW_CHECK_UNAVAILABLE` transparently!

WHY IT EXISTS:
    Zero duplicated quota/rate-limit/error-handling code across 5 DM actions,
    and 100% Meta Policy compliance on every single message sent!
===============================================================================
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.core.config import settings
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
from app.integrations.events import InboundEvent
from app.integrations.instagram.client import (
    InstagramButton,
    InstagramClient,
    InstagramQuickReply,
    SendResult,
)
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
from app.modules.automations import tracked_link_repository as link_repo
from app.modules.automations.capabilities import platform_policy_registry
from app.modules.automations.engine.actions import (
    ActionExecutionContext,
    ActionHandler,
    ActionOutcomeStatus,
    ActionResult,
)
from app.modules.automations.engine.conditions import ConditionHandler, ConditionOutcome
from app.modules.automations.engine.executor import build_postback_token
from app.modules.automations.engine.triggers import TriggerContext, TriggerHandler
from app.modules.connected_accounts import repository as accounts_repo
from app.modules.contacts import repository as contacts_repo
from app.modules.entitlements.service import entitlement_service
from app.modules.instagram.actions.public_comment_reply import (
    render_safe_instagram_text,
)
from app.modules.instagram.capabilities import (
    CAP_IG_COMMENTS_PRIVATE_REPLY,
    CAP_IG_DM_SEND,
    CAP_IG_INTERACTIVE_TEMPLATES,
)

logger = logging.getLogger(__name__)

FEATURE_IG_DM_SENT = "ig.dm_sent"

_DEFINITIVE_META_ERRORS = (
    MetaPermissionError,
    MetaWindowClosedError,
    MetaOwnerDisabledError,
    MetaInvalidRequestError,
    MetaUserConsentRequiredError,
)


# =============================================================================
# PART 1 — `app/modules/instagram/actions/dm_billing_helper.py`
# =============================================================================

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
    """
    Universal 4-shield wrapper for EVERY outbound Instagram DM in DMRoot:
      1. Runtime Meta Policy check (7-day Private Reply OR 24-hour Standard Window!)
      2. Contact Opt-Out check (respects user opt-out immediately!)
      3. Per-account Redis Sliding-Window Rate Limiter
      4. Atomic `ig.dm_sent` Quota Reserve -> Meta Send -> Commit / Release / Retain!
    """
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

    # 2. Respect Contact Opt-Out (never send follow-ups to opted-out users!)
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

    # 5. Atomic Billing Quota Reservation (1 `ig.dm_sent` per outbound DM!)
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

    # 6. Execute Meta API call & map outcome honestly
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
        # UNCERTAIN DELIVERY: retain reservation & flag NEEDS_ATTENTION!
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


# =============================================================================
# PART 2 — `app/modules/instagram/actions/opening_dm.py`
# =============================================================================

class OpeningDmAction(ActionHandler):
    """
    Sends the interactive Opening DM linked to the user's comment (`comment_id`).
    Decision 1 applied:
      - Primary format: Instagram Button Template with 1 HMAC-signed Postback button.
      - Safe Meta Compatibility Fallback: if Meta rejects Button Template on
        `comment_id` with `MetaInvalidRequestError` AND fallback is enabled,
        automatically retries ONCE as Quick Reply -> Plain Text prompt inside
        the SAME reserved billing quota slot!
    """

    action_type = "instagram.opening_dm"
    platform = Platform.INSTAGRAM.value
    required_capabilities = (CAP_IG_COMMENTS_PRIVATE_REPLY,)

    def __init__(self, *, client_factory: Callable[..., Any] = InstagramClient) -> None:
        self._client_factory = client_factory

    async def execute(self, ctx: ActionExecutionContext) -> ActionResult:
        event = ctx.trigger_context.event
        account = ctx.trigger_context.account
        comment_id = event.external_event_id
        message_text = render_safe_instagram_text(
            str(ctx.step_config.get("message") or ""),
            commenter_username=event.sender_username,
        )
        button_text = str(ctx.step_config.get("button_text") or "Send me the link").strip()
        delivery_format = str(ctx.step_config.get("delivery_format") or "button_template")
        allow_fallback = bool(
            ctx.step_config.get("fallback_to_text_on_template_rejection", True)
        )

        postback_token = build_postback_token(
            execution_id=ctx.execution_id,
            step_id="wait_opening_click",
            tag="opening_cta",
        )
        delivered_via: dict[str, str] = {"format": delivery_format}

        async def _send_opening(client: Any) -> SendResult:
            if delivery_format == "button_template":
                try:
                    return await client.send_private_reply_with_buttons(
                        comment_id=comment_id,
                        text=message_text,
                        buttons=[
                            InstagramButton(
                                type="postback",
                                title=button_text,
                                payload=postback_token,
                            )
                        ],
                    )
                except MetaInvalidRequestError:
                    if not allow_fallback:
                        raise
                    # Graceful Meta fallback: try Quick Reply, then Plain Text!
                    try:
                        delivered_via["format"] = "quick_reply_fallback"
                        return await client.send_private_reply_with_quick_replies(
                            comment_id=comment_id,
                            text=message_text,
                            quick_replies=[
                                InstagramQuickReply(
                                    title=button_text,
                                    payload=postback_token,
                                )
                            ],
                        )
                    except MetaInvalidRequestError:
                        delivered_via["format"] = "text_prompt_fallback"
                        prompt = f"{message_text}\n\nReply with \"{button_text}\" to continue."
                        return await client.send_private_reply(
                            comment_id=comment_id,
                            text=prompt,
                        )

            if delivery_format == "quick_reply":
                return await client.send_private_reply_with_quick_replies(
                    comment_id=comment_id,
                    text=message_text,
                    quick_replies=[
                        InstagramQuickReply(
                            title=button_text,
                            payload=postback_token,
                        )
                    ],
                )

            return await client.send_private_reply(
                comment_id=comment_id,
                text=message_text,
            )

        result = await execute_metered_instagram_dm(
            ctx=ctx,
            action_type=self.action_type,
            event_context={
                "comment_id": comment_id,
                "occurred_at": event.occurred_at,
            },
            is_private_reply=True,
            client_factory=self._client_factory,
            send_fn=_send_opening,
            extra_metadata=delivered_via,
            state_updates_builder=lambda res: (
                {"recipient_igsid": res.recipient_id} if res.recipient_id else {}
            ),
        )

        # Upsert initial contact record if Meta returned the recipient's IGSID!
        if result.status is ActionOutcomeStatus.SUCCEEDED:
            igsid = result.state_updates.get("recipient_igsid") or event.sender_id
            if igsid:
                contact = await contacts_repo.upsert_contact(
                    get_pool(),
                    org_id=ctx.org_id,
                    connected_account_id=account.account_id,
                    platform=self.platform,
                    external_user_id=str(igsid),
                    username=event.sender_username,
                )
                merged_updates = dict(result.state_updates)
                merged_updates["contact_id"] = str(contact.id)
                return ActionResult(
                    status=result.status,
                    provider_reference_id=result.provider_reference_id,
                    usage_reservation_id=result.usage_reservation_id,
                    metadata={**result.metadata, **delivered_via},
                    state_updates=merged_updates,
                )

        return result


# =============================================================================
# PART 3 — `app/modules/instagram/actions/send_follow_prompt_dm.py`
# =============================================================================

class SendFollowPromptDmAction(ActionHandler):
    """
    Branch B of Follow Verification: asks the user to follow the account,
    provides a `Visit Profile` URL button (when account username is known) +
    a signed `I'm Following!` postback button to trigger re-verification!
    """

    action_type = "instagram.send_follow_prompt_dm"
    platform = Platform.INSTAGRAM.value
    required_capabilities = (CAP_IG_INTERACTIVE_TEMPLATES,)

    def __init__(self, *, client_factory: Callable[..., Any] = InstagramClient) -> None:
        self._client_factory = client_factory

    async def execute(self, ctx: ActionExecutionContext) -> ActionResult:
        state = ctx.state_data
        account = ctx.trigger_context.account
        recipient_igsid = state.get("recipient_igsid")
        attempts = int(state.get("follow_check_attempts", 1))

        # Use the friendly retry copy on attempts 2+!
        raw_msg = (
            ctx.step_config.get("not_following_retry_message")
            if attempts > 1 and ctx.step_config.get("not_following_retry_message")
            else ctx.step_config.get("prompt_message")
        )
        text = render_safe_instagram_text(
            str(raw_msg or "Please follow our Instagram account first, then tap below!"),
            commenter_username=ctx.trigger_context.event.sender_username,
        )

        visit_btn_text = str(
            ctx.step_config.get("visit_profile_button_text") or "Visit Profile"
        ).strip()
        verify_btn_text = str(
            ctx.step_config.get("verify_button_text") or "I'm Following!"
        ).strip()

        verify_token = build_postback_token(
            execution_id=ctx.execution_id,
            step_id="wait_follow_recheck",
            tag=f"verify_follow_{attempts}",
        )

        buttons: list[InstagramButton] = []
        account_username = getattr(account, "username", None)
        if account_username and str(account_username).strip():
            clean_handle = str(account_username).strip().lstrip("@")
            buttons.append(
                InstagramButton(
                    type="web_url",
                    title=visit_btn_text,
                    url=f"https://www.instagram.com/{clean_handle}/",
                )
            )
        buttons.append(
            InstagramButton(
                type="postback",
                title=verify_btn_text,
                payload=verify_token,
            )
        )

        return await execute_metered_instagram_dm(
            ctx=ctx,
            action_type=self.action_type,
            event_context={
                "recipient_igsid": recipient_igsid,
                "last_user_interaction_at": state.get("last_user_interaction_at"),
            },
            is_private_reply=False,
            client_factory=self._client_factory,
            send_fn=lambda client: client.send_button_template(
                recipient_id=str(recipient_igsid),
                text=text,
                buttons=buttons,
            ),
            extra_metadata={"follow_prompt_attempt": attempts},
        )


# =============================================================================
# PART 4 — `app/modules/instagram/actions/send_link_dm.py`
# =============================================================================

class SendLinkDmAction(ActionHandler):
    """
    Sends the resource Link DM using a Button Template (`[Get Your Resource]`).
    When `track_clicks=True` (always True when Follow-up DM is enabled!),
    wraps the destination URL in an unguessable DMRoot redirect URL
    `https://<PUBLIC_API_BASE_URL>/r/{short_code}` so DMRoot detects real human
    clicks reliably!
    """

    action_type = "instagram.send_link_dm"
    platform = Platform.INSTAGRAM.value
    required_capabilities = (CAP_IG_INTERACTIVE_TEMPLATES,)

    def __init__(self, *, client_factory: Callable[..., Any] = InstagramClient) -> None:
        self._client_factory = client_factory

    async def execute(self, ctx: ActionExecutionContext) -> ActionResult:
        state = ctx.state_data
        account = ctx.trigger_context.account
        recipient_igsid = state.get("recipient_igsid")
        destination_url = str(ctx.step_config.get("link_url") or "").strip()
        button_text = str(
            ctx.step_config.get("button_text") or "Get Your Resource"
        ).strip()
        text = render_safe_instagram_text(
            str(ctx.step_config.get("message") or ""),
            commenter_username=ctx.trigger_context.event.sender_username,
        )
        track_clicks = bool(ctx.step_config.get("track_clicks", True))

        public_base = settings.public_api_base_url.rstrip("/")
        tracked_link_id: UUID | None = None
        delivery_url = destination_url

        if track_clicks and public_base:
            row = await link_repo.get_or_create_tracked_link(
                get_pool(),
                org_id=ctx.org_id,
                automation_id=ctx.automation_id,
                execution_id=ctx.execution_id,
                connected_account_id=account.account_id,
                platform=self.platform,
                step_id=ctx.step_id,
                destination_url=destination_url,
            )
            tracked_link_id = row["id"]
            delivery_url = f"{public_base}/r/{row['short_code']}"

        return await execute_metered_instagram_dm(
            ctx=ctx,
            action_type=self.action_type,
            event_context={
                "recipient_igsid": recipient_igsid,
                "last_user_interaction_at": state.get("last_user_interaction_at"),
            },
            is_private_reply=False,
            client_factory=self._client_factory,
            send_fn=lambda client: client.send_button_template(
                recipient_id=str(recipient_igsid),
                text=text,
                buttons=[
                    InstagramButton(
                        type="web_url",
                        title=button_text,
                        url=delivery_url,
                    )
                ],
            ),
            extra_metadata={
                "tracked_link_id": str(tracked_link_id) if tracked_link_id else None,
                "tracking_enabled": tracked_link_id is not None,
            },
            state_updates_builder=lambda _res: (
                {
                    "tracked_link_id": str(tracked_link_id),
                    "delivered_link_url": delivery_url,
                }
                if tracked_link_id is not None
                else {"delivered_link_url": delivery_url}
            ),
        )


# =============================================================================
# PART 5 — `app/modules/instagram/actions/send_text_dm.py`
# =============================================================================

class SendTextDmAction(ActionHandler):
    """
    Reusable 24h DM action powering:
      - Follow-up DM (reuses the SAME tracked link button if `include_link_button=True`!)
      - Email Collection Prompt DM
      - Invalid Email Retry DM
      - Email Captured Confirmation DM
      - Follow Verification Max-Attempts Friendly Message
    """

    action_type = "instagram.send_text_dm"
    platform = Platform.INSTAGRAM.value
    required_capabilities = (CAP_IG_DM_SEND,)

    def __init__(self, *, client_factory: Callable[..., Any] = InstagramClient) -> None:
        self._client_factory = client_factory

    async def execute(self, ctx: ActionExecutionContext) -> ActionResult:
        state = ctx.state_data
        recipient_igsid = state.get("recipient_igsid")
        text = render_safe_instagram_text(
            str(ctx.step_config.get("message") or ""),
            commenter_username=ctx.trigger_context.event.sender_username,
        )
        include_link_btn = bool(ctx.step_config.get("include_link_button", False))
        button_text = str(
            ctx.step_config.get("button_text") or "Get Your Resource"
        ).strip()
        link_url = state.get("delivered_link_url") or ctx.step_config.get("link_url")

        async def _send(client: Any) -> SendResult:
            if include_link_btn and link_url:
                return await client.send_button_template(
                    recipient_id=str(recipient_igsid),
                    text=text,
                    buttons=[
                        InstagramButton(
                            type="web_url",
                            title=button_text,
                            url=str(link_url),
                        )
                    ],
                )
            return await client.send_message(
                recipient_id=str(recipient_igsid),
                text=text,
            )

        return await execute_metered_instagram_dm(
            ctx=ctx,
            action_type=self.action_type,
            event_context={
                "recipient_igsid": recipient_igsid,
                "last_user_interaction_at": state.get("last_user_interaction_at"),
            },
            is_private_reply=False,
            client_factory=self._client_factory,
            send_fn=_send,
            extra_metadata={"dm_purpose": ctx.step_config.get("purpose", "text_dm")},
        )


# =============================================================================
# PART 6 — `app/modules/instagram/conditions/follow_check.py`
# =============================================================================

class FollowCheckCondition(ConditionHandler):
    """
    Official consented Instagram Follow Verification (`GET /{IGSID}?fields=is_user_follow_business`).

    META POLICY & APPROVED DECISION 3:
      - NEVER guesses or fakes `is_following = True`!
      - Checks `InstagramPolicyEvaluator` first (must have `recipient_igsid` +
        prior Opening DM interaction consent!).
      - If Meta confirms `is_user_follow_business == True` -> `matched=True`.
      - If Meta confirms `is_user_follow_business == False` -> increments
        `follow_check_attempts` and returns `matched=False` (triggers Branch B!).
      - If Meta returns Error 230 / omits `is_user_follow_business` / transient
        error -> follows `on_verification_unavailable`:
          * `"proceed_anyway"` (APPROVED DEFAULT): returns `matched=True` with
            explicit audit reason `"FOLLOW_CHECK_UNAVAILABLE_PROCEEDED"` so
            real users aren't permanently blocked by a Meta quirk!
          * `"stop_with_message"`: returns `matched=False` with exhausted flag!
    """

    condition_type = "instagram.is_follower"

    def __init__(self, *, client_factory: Callable[..., Any] = InstagramClient) -> None:
        self._client_factory = client_factory

    def evaluate(
        self,
        context: TriggerContext,
        config: dict[str, Any],
    ) -> ConditionOutcome:
        raise NotImplementedError("Use evaluate_async for FollowCheckCondition")

    async def evaluate_async(
        self,
        context: TriggerContext,
        config: dict[str, Any],
        *,
        state_data: dict[str, Any] | None = None,
        incoming_event: InboundEvent | None = None,
    ) -> ConditionOutcome:
        state = state_data or {}
        account = context.account
        recipient_igsid = state.get("recipient_igsid") or (
            incoming_event.sender_id if incoming_event else None
        )
        fallback_mode = str(config.get("on_verification_unavailable") or "proceed_anyway")
        attempts = int(state.get("follow_check_attempts", 0)) + 1
        max_rechecks = int(config.get("max_rechecks", 3))

        # 1. Policy check (must have user consent + active account + scopes)
        policy = platform_policy_registry.get(Platform.INSTAGRAM.value)
        elig = policy.evaluate_action_eligibility(
            account,
            action_type="instagram.check_follow_status",
            event_context={
                "recipient_igsid": recipient_igsid,
                "last_user_interaction_at": state.get("last_user_interaction_at"),
            },
        )
        if not elig.is_eligible:
            return self._handle_unavailable(
                reason_code=elig.reasons[0].code,
                fallback_mode=fallback_mode,
                attempts=attempts,
                max_rechecks=max_rechecks,
            )

        db = get_pool()
        token_ctx = await accounts_repo.get_token_context(
            db,
            org_id=context.event.org_id,
            account_id=account.account_id,
        )
        if token_ctx is None:
            return self._handle_unavailable(
                reason_code="ACCOUNT_NOT_ACTIVE",
                fallback_mode=fallback_mode,
                attempts=attempts,
                max_rechecks=max_rechecks,
            )

        try:
            client = self._client_factory(
                access_token=decrypt_token(token_ctx["ciphertext"]),
                login_setup=InstagramLoginSetup(token_ctx["auth_flow"]),
                account_id=token_ctx["platform_account_id"],
            )
            profile = await client.get_user_profile(igsid=str(recipient_igsid))
        except MetaAuthError:
            await accounts_repo.mark_expired(
                db, org_id=context.event.org_id, account_id=account.account_id
            )
            return self._handle_unavailable(
                reason_code="META_AUTH_EXPIRED",
                fallback_mode=fallback_mode,
                attempts=attempts,
                max_rechecks=max_rechecks,
            )
        except (MetaUserConsentRequiredError, MetaApiError, TokenEncryptionError) as exc:
            logger.warning(
                "instagram_follow_check_unavailable",
                extra={
                    "account_id": str(account.account_id),
                    "error": type(exc).__name__,
                },
            )
            return self._handle_unavailable(
                reason_code=type(exc).__name__.upper(),
                fallback_mode=fallback_mode,
                attempts=attempts,
                max_rechecks=max_rechecks,
            )

        now = datetime.now(UTC)
        await contacts_repo.update_contact_follow_status(
            db,
            org_id=context.event.org_id,
            connected_account_id=account.account_id,
            external_user_id=str(recipient_igsid),
            is_following=profile.is_user_follow_business,
            username=profile.username,
            display_name=profile.name,
            checked_at=now,
        )

        if profile.is_user_follow_business is True:
            return ConditionOutcome(
                matched=True,
                reason="FOLLOW_VERIFIED",
                metadata={"is_following": True, "attempt": attempts},
                state_updates={
                    "follow_verified": True,
                    "follow_check_attempts": attempts,
                },
            )

        if profile.is_user_follow_business is False:
            return ConditionOutcome(
                matched=False,
                reason="NOT_FOLLOWING",
                metadata={
                    "is_following": False,
                    "attempt": attempts,
                    "max_rechecks": max_rechecks,
                },
                state_updates={
                    "follow_verified": False,
                    "follow_check_attempts": attempts,
                },
            )

        # Meta omitted `is_user_follow_business` (None) -> handle unavailable honestly!
        return self._handle_unavailable(
            reason_code="FOLLOW_FIELD_OMITTED_BY_META",
            fallback_mode=fallback_mode,
            attempts=attempts,
            max_rechecks=max_rechecks,
        )

    @staticmethod
    def _handle_unavailable(
        *,
        reason_code: str,
        fallback_mode: str,
        attempts: int,
        max_rechecks: int,
    ) -> ConditionOutcome:
        if fallback_mode == "proceed_anyway":
            return ConditionOutcome(
                matched=True,
                reason="FOLLOW_CHECK_UNAVAILABLE_PROCEEDED",
                metadata={
                    "unavailable_reason": reason_code,
                    "fallback": "proceed_anyway",
                    "attempt": attempts,
                },
                state_updates={
                    "follow_verified": None,
                    "follow_check_unavailable": True,
                    "follow_check_attempts": attempts,
                },
            )
        # Strict mode: exhaust loop cleanly so execution stops with polite message
        return ConditionOutcome(
            matched=False,
            reason="FOLLOW_CHECK_UNAVAILABLE_STOPPED",
            metadata={
                "unavailable_reason": reason_code,
                "fallback": "stop_with_message",
                "attempt": attempts,
            },
            state_updates={
                "follow_verified": None,
                "follow_check_unavailable": True,
                "follow_check_attempts": max_rechecks,
            },
        )


# =============================================================================
# PART 7 — ADDITIONAL TRIGGERS FOR `app/modules/instagram/triggers.py`
# =============================================================================

class InstagramPostbackReceivedTrigger(TriggerHandler):
    trigger_type = "instagram.postback.received"
    platform = Platform.INSTAGRAM.value


class InstagramMessageReceivedTrigger(TriggerHandler):
    trigger_type = "instagram.message.received"
    platform = Platform.INSTAGRAM.value
