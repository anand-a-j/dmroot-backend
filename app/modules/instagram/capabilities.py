"""
Instagram automation capabilities, official Meta API support classifications,
and exact OAuth scope mappings for both `instagram_login` and `unified` setups.
"""

from __future__ import annotations

from typing import Final

from app.integrations.meta.meta_constants import InstagramLoginSetup
from app.modules.automations.capabilities import CapabilityRequirement
from app.modules.automations.enums import CapabilityStatus

CAP_IG_COMMENTS_RECEIVE: Final[str] = "instagram.comments.receive"
CAP_IG_COMMENTS_PUBLIC_REPLY: Final[str] = "instagram.comments.public_reply"
CAP_IG_COMMENTS_PRIVATE_REPLY: Final[str] = "instagram.comments.private_reply"
CAP_IG_MEDIA_LIST: Final[str] = "instagram.media.list"
CAP_IG_DM_SEND: Final[str] = "instagram.dm.send"
CAP_IG_INTERACTIVE_TEMPLATES: Final[str] = "instagram.interactive.templates"
CAP_IG_STORY_REPLY_RECEIVE: Final[str] = "instagram.story_reply.receive"
CAP_IG_FOLLOW_GATE_COMMENT_TIME: Final[str] = "instagram.follow_gate.comment_time"
CAP_IG_FOLLOW_GATE_CONSENTED_DM: Final[str] = "instagram.follow_gate.consented_dm"

INSTAGRAM_CAPABILITIES: Final[dict[str, CapabilityRequirement]] = {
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
            "No further DMs may be sent until the commenter clicks a button or replies (opening the 24-hour window)."
        ),
    ),
    CAP_IG_MEDIA_LIST: CapabilityRequirement(
        code=CAP_IG_MEDIA_LIST,
        name="List Instagram Media",
        description="Lists the account's posts and reels with cursor pagination so automations can target specific media.",
        status=CapabilityStatus.SUPPORTED,
        restriction_note="Organic feed posts and reels supported; boosted/ad metadata requires Business Manager ad scopes.",
    ),
    CAP_IG_DM_SEND: CapabilityRequirement(
        code=CAP_IG_DM_SEND,
        name="Send Direct Message (24-Hour Window)",
        description="Sends follow-up, link, or email-collection DMs inside an open 24-hour customer messaging window.",
        status=CapabilityStatus.RESTRICTED,
        restriction_note=(
            "Requires an open 24-hour user-initiated messaging window. "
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
        description="Verify whether a commenter follows the account before they message you.",
        status=CapabilityStatus.UNSUPPORTED,
        restriction_note=(
            "Unsupported by Meta API (Error 230: user messaging consent required). "
            "Use the 2-step Opening DM -> Consented Follow Verification flow instead."
        ),
    ),
    CAP_IG_FOLLOW_GATE_CONSENTED_DM: CapabilityRequirement(
        code=CAP_IG_FOLLOW_GATE_CONSENTED_DM,
        name="Consented Two-Step Follower Verification",
        description=(
            "Officially checks `is_user_follow_business` via GET /{IGSID} ONLY after "
            "the user taps the Opening DM button or replies in DM."
        ),
        status=CapabilityStatus.RESTRICTED,
        restriction_note=(
            "Meta sends no webhook when a user taps Follow; users tap 'Check Again' to re-verify. "
            "If Meta withholds follow status (Error 230 or restricted account), DMRoot falls back cleanly."
        ),
    ),
}

INSTAGRAM_CAPABILITY_SCOPES: Final[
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
