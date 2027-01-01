"""
Official consented Instagram Follow Verification (`GET /{IGSID}?fields=is_user_follow_business`).
Runs ONLY after the user interacts with the Opening DM (establishing Meta user consent).
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from app.core.database import get_pool
from app.core.enum.platform import Platform
from app.core.security import TokenEncryptionError, decrypt_token
from app.integrations.events import InboundEvent
from app.integrations.instagram.client import InstagramClient
from app.integrations.meta.errors import (
    MetaApiError,
    MetaAuthError,
    MetaUserConsentRequiredError,
)
from app.integrations.meta.meta_constants import InstagramLoginSetup
from app.modules.automations.capabilities import platform_policy_registry
from app.modules.automations.engine.conditions import ConditionHandler, ConditionOutcome
from app.modules.automations.engine.triggers import TriggerContext
from app.modules.connected_accounts import repository as accounts_repo
from app.modules.contacts import repository as contacts_repo

logger = logging.getLogger(__name__)


class FollowCheckCondition(ConditionHandler):
    """
    Checks official follow status via Meta User Profile API.
    Never fakes `is_following = True`; handles Error 230 / unavailable honestly
    using configurable `on_verification_unavailable` (default: `proceed_anyway`).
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
        fallback_mode = str(
            config.get("on_verification_unavailable") or "proceed_anyway"
        )
        attempts = int(state.get("follow_check_attempts", 0)) + 1
        max_rechecks = int(config.get("max_rechecks", 3))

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
