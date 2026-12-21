"""
===============================================================================
LEARNING BLUEPRINT — PHASE 2, STEP 6
===============================================================================
WHERE TO ADD:
    app/modules/instagram/policy.py

WHAT THIS CODE DOES:
    Implements `InstagramPolicyEvaluator(PlatformPolicyEvaluator)` to validate:
      1. Account readiness before creating/updating/activating an automation:
         - Connected account platform == 'instagram'
         - Connected account status == 'active'
         - Access token is not expired
         - Account is subscribed to Meta webhooks (`webhook_subscribed_at` set)
         - Every required capability is supported (never silently skips unsupported!)
         - Every required OAuth scope for `account.auth_flow` is in `granted_permissions`
      2. Action-level runtime eligibility right before calling Meta:
         - `instagram.private_comment_reply`: checks 7-day `PRIVATE_REPLY_WINDOW`
           from comment `occurred_at`, plus valid `comment_id` and message scopes.
         - `instagram.public_comment_reply`: checks valid `comment_id` and comment scopes.

WHY IT EXISTS:
    Section 17 requires a dedicated platform-specific eligibility layer so Meta's
    strict rules (scopes, login setups, 7-day window, unsupported Follow Gate)
    are enforced consistently at BOTH configuration time and execution time.
===============================================================================
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from app.core.enum.platform import Platform, PlatformAccountStatus
from app.integrations.meta import meta_constants as c
from app.integrations.meta.meta_constants import InstagramLoginSetup
from app.modules.automations.capabilities import (
    AccountCapabilityContext,
    CapabilityRequirement,
    EligibilityCheckResult,
    EligibilityReason,
    PlatformPolicyEvaluator,
)
from app.modules.automations.enums import CapabilityStatus
from app.modules.instagram.capabilities import (
    CAP_IG_COMMENTS_PRIVATE_REPLY,
    CAP_IG_COMMENTS_PUBLIC_REPLY,
    CAP_IG_DM_SEND,
    INSTAGRAM_CAPABILITIES,
    INSTAGRAM_CAPABILITY_SCOPES,
)


class InstagramPolicyEvaluator(PlatformPolicyEvaluator):
    platform = Platform.INSTAGRAM.value

    def list_capabilities(self) -> dict[str, CapabilityRequirement]:
        return dict(INSTAGRAM_CAPABILITIES)

    def _check_base_account_health(
        self,
        account: AccountCapabilityContext,
        *,
        now: datetime,
    ) -> list[EligibilityReason]:
        reasons: list[EligibilityReason] = []

        if account.platform != self.platform:
            reasons.append(
                EligibilityReason(
                    code="PLATFORM_MISMATCH",
                    message=(
                        f"Expected an Instagram account, got '{account.platform}'"
                    ),
                )
            )
            return reasons

        if account.status != PlatformAccountStatus.ACTIVE.value:
            reasons.append(
                EligibilityReason(
                    code="ACCOUNT_NOT_ACTIVE",
                    message=(
                        f"Instagram account status is '{account.status}'. "
                        "Reconnect the account before running automations."
                    ),
                )
            )

        if account.token_expires_at is not None and account.token_expires_at <= now:
            reasons.append(
                EligibilityReason(
                    code="TOKEN_EXPIRED",
                    message="Instagram access token has expired. Please reconnect the account.",
                )
            )

        if account.webhook_subscribed_at is None:
            reasons.append(
                EligibilityReason(
                    code="WEBHOOK_NOT_SUBSCRIBED",
                    message=(
                        "Instagram account is not subscribed to webhooks. "
                        "Reconnect the account to receive real-time comment events."
                    ),
                )
            )

        return reasons

    def evaluate_account_for_capabilities(
        self,
        account: AccountCapabilityContext,
        *,
        required_capabilities: tuple[str, ...],
        now: datetime | None = None,
    ) -> EligibilityCheckResult:
        current_time = now or datetime.now(UTC)
        reasons = self._check_base_account_health(account, now=current_time)
        missing_permissions: list[str] = []
        unsupported_capabilities: list[str] = []

        try:
            login_setup = InstagramLoginSetup(account.auth_flow)
        except ValueError:
            reasons.append(
                EligibilityReason(
                    code="INVALID_AUTH_FLOW",
                    message=f"Unsupported Instagram auth_flow '{account.auth_flow}'",
                )
            )
            return EligibilityCheckResult(
                is_eligible=False,
                reasons=tuple(reasons),
            )

        granted = set(account.granted_permissions)

        for cap_code in required_capabilities:
            spec = INSTAGRAM_CAPABILITIES.get(cap_code)
            if spec is None:
                unsupported_capabilities.append(cap_code)
                reasons.append(
                    EligibilityReason(
                        code="UNKNOWN_CAPABILITY",
                        message=f"Capability '{cap_code}' is not recognized for Instagram",
                        capability=cap_code,
                    )
                )
                continue

            if spec.status is CapabilityStatus.UNSUPPORTED:
                unsupported_capabilities.append(cap_code)
                reasons.append(
                    EligibilityReason(
                        code="CAPABILITY_UNSUPPORTED",
                        message=spec.restriction_note
                        or f"Capability '{cap_code}' is unsupported on Instagram",
                        capability=cap_code,
                    )
                )
                continue

            needed_scopes = INSTAGRAM_CAPABILITY_SCOPES.get(cap_code, {}).get(
                login_setup, ()
            )
            for scope in needed_scopes:
                if scope not in granted and scope not in missing_permissions:
                    missing_permissions.append(scope)

        if missing_permissions:
            reasons.append(
                EligibilityReason(
                    code="MISSING_PERMISSIONS",
                    message=(
                        "Connected Instagram account is missing required Meta permissions: "
                        + ", ".join(missing_permissions)
                    ),
                )
            )

        return EligibilityCheckResult(
            is_eligible=len(reasons) == 0,
            reasons=tuple(reasons),
            missing_permissions=tuple(missing_permissions),
            unsupported_capabilities=tuple(unsupported_capabilities),
        )

    def evaluate_action_eligibility(
        self,
        account: AccountCapabilityContext,
        *,
        action_type: str,
        event_context: Mapping[str, Any],
        now: datetime | None = None,
    ) -> EligibilityCheckResult:
        current_time = now or datetime.now(UTC)

        action_to_capability = {
            "instagram.public_comment_reply": CAP_IG_COMMENTS_PUBLIC_REPLY,
            "instagram.private_comment_reply": CAP_IG_COMMENTS_PRIVATE_REPLY,
            "instagram.send_dm": CAP_IG_DM_SEND,
        }
        cap = action_to_capability.get(action_type)
        if cap is None:
            return EligibilityCheckResult(
                is_eligible=False,
                reasons=(
                    EligibilityReason(
                        code="UNSUPPORTED_ACTION",
                        message=f"Action '{action_type}' is not supported on Instagram",
                    ),
                ),
            )

        base_check = self.evaluate_account_for_capabilities(
            account,
            required_capabilities=(cap,),
            now=current_time,
        )
        reasons = list(base_check.reasons)

        # Action-specific Meta platform rules:
        if action_type in (
            "instagram.public_comment_reply",
            "instagram.private_comment_reply",
        ):
            comment_id = event_context.get("comment_id")
            if not comment_id or not str(comment_id).strip():
                reasons.append(
                    EligibilityReason(
                        code="MISSING_COMMENT_ID",
                        message="Comment ID is missing from event context",
                        capability=cap,
                    )
                )

        if action_type == "instagram.private_comment_reply":
            occurred_at = event_context.get("occurred_at")
            if isinstance(occurred_at, datetime):
                # Enforce Meta's official 7-day Private Reply eligibility window!
                if current_time - occurred_at > c.PRIVATE_REPLY_WINDOW:
                    reasons.append(
                        EligibilityReason(
                            code="PRIVATE_REPLY_WINDOW_EXPIRED",
                            message=(
                                "Comment is older than Meta's 7-day Private Reply window "
                                "and is no longer eligible for a private reply."
                            ),
                            capability=cap,
                        )
                    )

        if action_type == "instagram.send_dm":
            occurred_at = event_context.get("occurred_at")
            if isinstance(occurred_at, datetime):
                # Enforce Meta's official 24-hour standard messaging window!
                if current_time - occurred_at > c.MESSAGING_WINDOW:
                    reasons.append(
                        EligibilityReason(
                            code="MESSAGING_WINDOW_EXPIRED",
                            message="Outside Meta's 24-hour customer messaging window.",
                            capability=cap,
                        )
                    )

        return EligibilityCheckResult(
            is_eligible=len(reasons) == 0,
            reasons=tuple(reasons),
            missing_permissions=base_check.missing_permissions,
            unsupported_capabilities=base_check.unsupported_capabilities,
        )
