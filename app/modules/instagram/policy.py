"""
Instagram Meta-first policy & eligibility evaluator (configuration time + runtime).

Enforces centrally:
  - Account status, non-expired token, webhook subscription, granted OAuth scopes.
  - Meta's 7-day Private Reply window for Opening DM / Private Reply.
  - Meta's 24-hour Standard Messaging Window (with 5-min safety buffer) for all
    subsequent DMs (Follow Prompt, Email Prompt, Link DM, Follow-up DM).
  - User messaging consent requirement before Follow Verification (`GET /{IGSID}`).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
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
    CAP_IG_FOLLOW_GATE_CONSENTED_DM,
    CAP_IG_INTERACTIVE_TEMPLATES,
    INSTAGRAM_CAPABILITIES,
    INSTAGRAM_CAPABILITY_SCOPES,
)

_ACTION_TO_CAPABILITY: dict[str, str] = {
    "instagram.public_comment_reply": CAP_IG_COMMENTS_PUBLIC_REPLY,
    "instagram.private_comment_reply": CAP_IG_COMMENTS_PRIVATE_REPLY,
    "instagram.opening_dm": CAP_IG_COMMENTS_PRIVATE_REPLY,
    "instagram.send_follow_prompt_dm": CAP_IG_INTERACTIVE_TEMPLATES,
    "instagram.send_link_dm": CAP_IG_INTERACTIVE_TEMPLATES,
    "instagram.send_text_dm": CAP_IG_DM_SEND,
    "instagram.send_dm": CAP_IG_DM_SEND,
    "instagram.check_follow_status": CAP_IG_FOLLOW_GATE_CONSENTED_DM,
}

_WINDOW_24H_ACTIONS = frozenset(
    {
        "instagram.send_follow_prompt_dm",
        "instagram.send_link_dm",
        "instagram.send_text_dm",
        "instagram.send_dm",
    }
)


def _parse_iso_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            dt = datetime.fromisoformat(value)
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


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
                    message=f"Expected an Instagram account, got '{account.platform}'",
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
                        "Reconnect the account to receive real-time events."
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
            return EligibilityCheckResult(is_eligible=False, reasons=tuple(reasons))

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

        cap = _ACTION_TO_CAPABILITY.get(action_type)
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

        # 1. Comment-linked actions (Public Reply + Opening DM / Private Reply)
        if action_type in (
            "instagram.public_comment_reply",
            "instagram.private_comment_reply",
            "instagram.opening_dm",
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

        if action_type in ("instagram.private_comment_reply", "instagram.opening_dm"):
            occurred_at = _parse_iso_datetime(event_context.get("occurred_at"))
            if (
                occurred_at is not None
                and (current_time - occurred_at) > c.PRIVATE_REPLY_WINDOW
            ):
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

        # 2. Post-Opening DM actions (STRICT 24-hour Standard Messaging Window!)
        if action_type in _WINDOW_24H_ACTIONS:
            recipient_igsid = event_context.get("recipient_igsid")
            if not recipient_igsid or not str(recipient_igsid).strip():
                reasons.append(
                    EligibilityReason(
                        code="MISSING_RECIPIENT_IGSID",
                        message="User must interact with the Opening DM before sending follow-up DMs.",
                        capability=cap,
                    )
                )

            last_interaction = _parse_iso_datetime(
                event_context.get("last_user_interaction_at")
                or event_context.get("occurred_at")
            )
            if last_interaction is None:
                reasons.append(
                    EligibilityReason(
                        code="MESSAGING_WINDOW_NOT_OPEN",
                        message=(
                            "Cannot send standard DM before the user clicks the Opening DM "
                            "button or replies (Meta 24-hour messaging window rule)."
                        ),
                        capability=cap,
                    )
                )
            else:
                safe_buffer = getattr(
                    c, "MESSAGING_WINDOW_SAFE_BUFFER", timedelta(minutes=5)
                )
                effective_window = c.MESSAGING_WINDOW - safe_buffer
                if (current_time - last_interaction) > effective_window:
                    reasons.append(
                        EligibilityReason(
                            code="MESSAGING_WINDOW_EXPIRED",
                            message=(
                                "More than 24 hours have passed since the user's last DM "
                                "interaction. Meta policy blocks further automated messages."
                            ),
                            capability=cap,
                        )
                    )

        # 3. Consented Follow Verification (`GET /{IGSID}?fields=is_user_follow_business`)
        if action_type == "instagram.check_follow_status":
            if not event_context.get("recipient_igsid"):
                reasons.append(
                    EligibilityReason(
                        code="MISSING_RECIPIENT_IGSID",
                        message="IGSID is required to check follower status.",
                        capability=cap,
                    )
                )
            if _parse_iso_datetime(event_context.get("last_user_interaction_at")) is None:
                reasons.append(
                    EligibilityReason(
                        code="USER_CONSENT_REQUIRED",
                        message="User must interact with the Opening DM before follow verification.",
                        capability=cap,
                    )
                )

        return EligibilityCheckResult(
            is_eligible=len(reasons) == 0,
            reasons=tuple(reasons),
            missing_permissions=base_check.missing_permissions,
            unsupported_capabilities=base_check.unsupported_capabilities,
        )
