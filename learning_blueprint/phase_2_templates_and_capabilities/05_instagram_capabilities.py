"""
===============================================================================
LEARNING BLUEPRINT — PHASE 2, STEP 5
===============================================================================
WHERE TO ADD:
    app/modules/instagram/capabilities.py

WHAT THIS CODE DOES:
    Declares every Instagram automation capability, its official Meta API
    support status (verified 2026-12-20), any documented restriction notes,
    and the EXACT OAuth scopes required under BOTH Meta login setups:
      - `instagram_login` (Business Login for Instagram)
      - `unified` (Facebook Login for Business)

WHY IT EXISTS:
    1. Single source of truth for Instagram capabilities and scope mapping—
       never scatter `"instagram_manage_messages"` checks across routers/services.
    2. Explicitly models **unsupported / restricted features** such as the
       Comment-Time Follow Gate so both API validation and the frontend UI
       explain Meta's real rules honestly instead of faking verification!
===============================================================================
"""

from __future__ import annotations

from typing import Final

from app.integrations.meta.meta_constants import InstagramLoginSetup
from app.modules.automations.capabilities import CapabilityRequirement
from app.modules.automations.enums import CapabilityStatus

# -----------------------------------------------------------------------------
# Canonical Instagram Capability Codes
# -----------------------------------------------------------------------------
CAP_IG_COMMENTS_RECEIVE: Final[str] = "instagram.comments.receive"
CAP_IG_COMMENTS_PUBLIC_REPLY: Final[str] = "instagram.comments.public_reply"
CAP_IG_COMMENTS_PRIVATE_REPLY: Final[str] = "instagram.comments.private_reply"
CAP_IG_MEDIA_LIST: Final[str] = "instagram.media.list"
CAP_IG_DM_SEND: Final[str] = "instagram.dm.send"
CAP_IG_STORY_REPLY_RECEIVE: Final[str] = "instagram.story_reply.receive"

# Explicitly tracked Follow Gate capabilities (official Meta API reality, 2026-12-20):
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
        name="Private Reply to Comment",
        description="Sends one DM linked to a comment (POST /{ig-id}/messages with recipient.comment_id).",
        status=CapabilityStatus.RESTRICTED,
        restriction_note=(
            "Meta allows at most ONE private reply per comment within 7 days of comment creation. "
            "No further DMs may be sent until the commenter replies (opening the 24-hour messaging window)."
        ),
    ),
    CAP_IG_MEDIA_LIST: CapabilityRequirement(
        code=CAP_IG_MEDIA_LIST,
        name="List Instagram Media",
        description="Lists the account's posts and reels so automations can target specific media.",
        status=CapabilityStatus.SUPPORTED,
        restriction_note="Organic feed posts and reels supported; boosted/ad metadata requires Business Manager ad scopes.",
    ),
    CAP_IG_DM_SEND: CapabilityRequirement(
        code=CAP_IG_DM_SEND,
        name="Send Direct Message",
        description="Sends a DM inside an active 24-hour customer messaging window.",
        status=CapabilityStatus.RESTRICTED,
        restriction_note="Requires an open 24-hour user-initiated messaging window.",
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
            "Unsupported by Meta API: GET /{IGSID}?fields=is_user_follow_business requires "
            "prior user messaging consent, and Instagram provides no follow webhook. "
            "DMRoot never scrapes or fakes follow verification."
        ),
    ),
    CAP_IG_FOLLOW_GATE_CONSENTED_DM: CapabilityRequirement(
        code=CAP_IG_FOLLOW_GATE_CONSENTED_DM,
        name="Two-Step Consented Follower Check",
        description="Checks is_user_follow_business ONLY after the user replies to your DM / taps a quick reply.",
        status=CapabilityStatus.RESTRICTED,
        restriction_note="Planned for Phase 6 once wait-for-reply execution state is enabled.",
    ),
}


# Exact OAuth scopes required per capability, separated by login setup!
# Verified against Meta docs (2026-12-20) and `app/integrations/meta/meta_constants.py`.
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
}
