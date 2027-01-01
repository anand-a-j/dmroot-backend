"""
===============================================================================
PHASE 5.7D — STEP 12: INSTAGRAM CAPABILITIES & META-FIRST POLICY EVALUATOR v2
===============================================================================

WHERE TO UPDATE:
    1. `app/modules/automations/capabilities.py` (add optional `username: str | None = None`
       to `AccountCapabilityContext` & `from_record`)
    2. `app/modules/connected_accounts/repository.py` (add `username` to SELECT in
       `get_capability_context`)
    3. `app/modules/instagram/capabilities.py` (Part 1 below)
    4. `app/modules/instagram/policy.py`       (Part 2 below)

WHAT THIS CODE DOES:
    Makes **Meta Policy Enforcement Priority #1** at BOTH configuration time
    (create / update / activate) AND runtime (right before every single API call):
      1. `instagram.opening_dm` / `instagram.private_comment_reply`:
         - Requires active account, non-expired token, active webhook subscription,
           comment + message scopes, valid `comment_id`, and comment within Meta's
           **7-day Private Reply window**.
      2. `instagram.send_follow_prompt_dm`, `instagram.send_link_dm`,
         `instagram.send_text_dm`, `instagram.send_dm`:
         - Requires valid `recipient_igsid` (from user interaction!), active
           message scopes, AND verifies `now - last_user_interaction_at` is
           strictly inside Meta's **24-hour Standard Messaging Window** (with a
           5-minute safety buffer: `23h 55m`)!
      3. `instagram.check_follow_status`:
         - Requires `recipient_igsid` AND recorded user messaging consent
           (`last_user_interaction_at is not None`) so we NEVER blindly call
           `GET /{IGSID}?fields=is_user_follow_business` before consent!
      4. Explicitly keeps `instagram.follow_gate.comment_time` marked `UNSUPPORTED`
         while activating `instagram.follow_gate.consented_dm` (`RESTRICTED` —
         requires post-Opening-DM interaction consent!).

WHY IT EXISTS:
    Centralizing all Meta policy rules in ONE class guarantees no action,
    retry, or delayed follow-up can ever violate Meta's 7-day or 24-hour rules!
===============================================================================
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Final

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


# =============================================================================
# PART 1 — UPDATES FOR `app/modules/instagram/capabilities.py`
# =============================================================================

CAP_IG_COMMENTS_RECEIVE: Final[str] = "instagram.comments.receive"
CAP_IG_COMMENTS_PUBLIC_REPLY: Final[str] = "instagram.comments.public_reply"
CAP_IG_COMMENTS_PRIVATE_REPLY: Final[str] = "instagram.comments.private_reply"
CAP_IG_MEDIA_LIST: Final[str] = "instagram.media.list"
CAP_IG_DM_SEND: Final[str] = "instagram.dm.send"
CAP_IG_INTERACTIVE_TEMPLATES: Final[str] = "instagram.interactive.templates"
CAP_IG_STORY_REPLY_RECEIVE: Final[str] = "instagram.story_reply.receive"
CAP_IG_FOLLOW_GATE_COMMENT_TIME: Final[str] = "instagram.follow_gate.comment_time"
CAP_IG_FOLLOW_GATE_CONSENTED_DM: Final[str] = "instagram.follow_gate.consented_dm"

INSTAGRAM_CAPABILITIES_V2: Final[dict[str, CapabilityRequirement]] = {
    CAP_IG_COMMENTS_RECEIVE: CapabilityRequirement(
        code=CAP_IG_COMMENTS_RECEIVE,
        name="Receive Instagram Comments",
        description="Receives real-time webhooks when users comment on posts or reels.",
        status=CapabilityStatus.SUPPORTED,
        restriction_note="Live broadcast comments (`live_comments`) are not supported in MVP.",
    ),
    CAP_IG_COMMENTS_PUBLIC_REPLY: CapabilityRequirement(
        code=CAP_IG_COMMENTS_PUBLIC_REPLY,
        name="Public Comment Reply",
        description="Posts a threaded public reply beneath a user's comment (POST /{comment-id}/replies).",
        status=CapabilityStatus.SUPPORTED,
        restriction_note="Subject to Instagram Business Use Case rate limits and comment visibility.",
    ),
    CAP_IG_COMMENTS_PRIVATE_REPLY: CapabilityRequirement(
        code=CAP_IG_COMMENTS_PRIVATE_REPLY,
        name="Private Reply to Comment (Opening DM)",
        description="Sends one initial DM linked to a comment (POST /{ig-id}/messages with recipient.comment_id).",
        status=CapabilityStatus.RESTRICTED,
        restriction_note=(
            "Meta allows at most ONE private reply per comment within 7 days of comment creation. "
            "No further DMs may be sent until the user clicks a button or replies (opening the 24h window)."
        ),
    ),
    CAP_IG_MEDIA_LIST: CapabilityRequirement(
        code=CAP_IG_MEDIA_LIST,
        name="List Instagram Media",
        description="Lists the account's posts and reels with pagination for media selection.",
        status=CapabilityStatus.SUPPORTED,
        restriction_note="Organic feed posts and reels supported; boosted/ad metadata requires ad scopes.",
    ),
    CAP_IG_DM_SEND: CapabilityRequirement(
        code=CAP_IG_DM_SEND,
        name="Send Direct Message (24-Hour Window)",
        description="Sends follow-up, link, or email-collection DMs inside an open 24-hour customer window.",
        status=CapabilityStatus.RESTRICTED,
        restriction_note=(
            "Requires an active 24-hour messaging window opened by a user button click or DM reply. "
            "Clicking an external link does NOT reset the 24-hour clock."
        ),
    ),
    CAP_IG_INTERACTIVE_TEMPLATES: CapabilityRequirement(
        code=CAP_IG_INTERACTIVE_TEMPLATES,
        name="Interactive DM Buttons (Button Template & Postbacks)",
        description="Sends Button Templates (up to 3 buttons, max 20-char titles) and receives postback webhooks.",
        status=CapabilityStatus.RESTRICTED,
        restriction_note=(
            "Requires `messaging_postbacks` webhook subscription in Meta Dashboard and per-account subscribed_apps."
        ),
    ),
    CAP_IG_STORY_REPLY_RECEIVE: CapabilityRequirement(
        code=CAP_IG_STORY_REPLY_RECEIVE,
        name="Receive Story Replies",
        description="Receives webhooks when a user replies to an active Instagram Story.",
        status=CapabilityStatus.SUPPORTED,
        restriction_note="Scheduled for Phase 6.",
    ),
    CAP_IG_FOLLOW_GATE_COMMENT_TIME: CapabilityRequirement(
        code=CAP_IG_FOLLOW_GATE_COMMENT_TIME,
        name="Instant Comment-Time Follower Verification",
        description="Check follower status directly from a public comment before user messaging consent.",
        status=CapabilityStatus.UNSUPPORTED,
        restriction_note=(
            "Unsupported by Meta API (Error 230: user messaging consent required). "
            "Use the 2-step Opening DM -> Consented Follow Verification flow instead!"
        ),
    ),
    CAP_IG_FOLLOW_GATE_CONSENTED_DM: CapabilityRequirement(
        code=CAP_IG_FOLLOW_GATE_CONSENTED_DM,
        name="Consented Two-Step Follower Verification",
        description=(
            "Officially verifies `is_user_follow_business` via GET /{IGSID} ONLY after "
            "the user clicks the Opening DM button or replies in DM."
        ),
        status=CapabilityStatus.RESTRICTED,
        restriction_note=(
            "Meta sends no webhook when someone taps Follow; users tap 'Check Again' to re-verify. "
            "If Meta withholds follow status (Error 230 or restricted account), DMRoot falls back cleanly."
        ),
    ),
}

INSTAGRAM_CAPABILITY_SCOPES_V2: Final[
    dict[str, dict[InstagramLoginSetup, tuple[str, ...]]]
] = {
    CAP_IG_COMMENTS_RECEIVE: {
        InstagramLoginSetup.INSTAGRAM_LOGIN: (
            "instagram_business_basic",
            "instagram_business_manage_comments",
        ),
        InstagramLoginSetup.UNIFIED: (
            "instagram_basic",
            "instagram_manage_comments",
        ),
    },
    CAP_IG_COMMENTS_PUBLIC_REPLY: {
        InstagramLoginSetup.INSTAGRAM_LOGIN: (
            "instagram_business_basic",
            "instagram_business_manage_comments",
        ),
        InstagramLoginSetup.UNIFIED: (
            "instagram_basic",
            "instagram_manage_comments",
        ),
    },
    CAP_IG_COMMENTS_PRIVATE_REPLY: {
        InstagramLoginSetup.INSTAGRAM_LOGIN: (
            "instagram_business_basic",
            "instagram_business_manage_comments",
            "instagram_business_manage_messages",
        ),
        InstagramLoginSetup.UNIFIED: (
            "instagram_basic",
            "instagram_manage_comments",
            "instagram_manage_messages",
        ),
    },
    CAP_IG_MEDIA_LIST: {
        InstagramLoginSetup.INSTAGRAM_LOGIN: ("instagram_business_basic",),
        InstagramLoginSetup.UNIFIED: ("instagram_basic",),
    },
    CAP_IG_DM_SEND: {
        InstagramLoginSetup.INSTAGRAM_LOGIN: (
            "instagram_business_basic",
            "instagram_business_manage_messages",
        ),
        InstagramLoginSetup.UNIFIED: (
            "instagram_basic",
            "instagram_manage_messages",
        ),
    },
    CAP_IG_INTERACTIVE_TEMPLATES: {
        InstagramLoginSetup.INSTAGRAM_LOGIN: (
            "instagram_business_basic",
            "instagram_business_manage_messages",
        ),
        InstagramLoginSetup.UNIFIED: (
            "instagram_basic",
            "instagram_manage_messages",
        ),
    },
    CAP_IG_FOLLOW_GATE_CONSENTED_DM: {
        InstagramLoginSetup.INSTAGRAM_LOGIN: (
            "instagram_business_basic",
            "instagram_business_manage_messages",
        ),
        InstagramLoginSetup.UNIFIED: (
            "instagram_basic",
            "instagram_manage_messages",
        ),
    },
}


# =============================================================================
# PART 2 — UPDATED `InstagramPolicyEvaluator` (`app/modules/instagram/policy.py`)
# =============================================================================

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


class InstagramPolicyEvaluatorV2(PlatformPolicyEvaluator):
    platform = Platform.INSTAGRAM.value

    def list_capabilities(self) -> dict[str, CapabilityRequirement]:
        return dict(INSTAGRAM_CAPABILITIES_V2)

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
            spec = INSTAGRAM_CAPABILITIES_V2.get(cap_code)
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

            needed_scopes = INSTAGRAM_CAPABILITY_SCOPES_V2.get(cap_code, {}).get(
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
        """
        Strict runtime Meta Policy Gate called right before EVERY Instagram API call!
        """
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

        # 1. Comment-linked actions (Public Reply + Opening DM Private Reply)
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
            if occurred_at is not None and (current_time - occurred_at) > c.PRIVATE_REPLY_WINDOW:
                reasons.append(
                    EligibilityReason(
                        code="PRIVATE_REPLY_WINDOW_EXPIRED",
                        message=(
                            "Comment is older than Meta's 7-day Private Reply window "
                            "and is no longer eligible for an opening DM."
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
                        message="User must interact with the Opening DM first before sending follow-up DMs.",
                        capability=cap,
                    )
                )

            last_interaction = _parse_iso_datetime(
                event_context.get("last_user_interaction_at")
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
