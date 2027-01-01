"""
===============================================================================
PHASE 5.7B — STEP 6: META CONSTANTS, ERROR MAPPING & NORMALIZED INBOUND EVENTS
===============================================================================

WHERE TO UPDATE:
    1. `app/integrations/meta/meta_constants.py`
    2. `app/integrations/meta/errors.py`
    3. `app/integrations/events.py`

WHAT THIS CODE DOES:
    1. Adds `"messaging_postbacks"` to `INSTAGRAM_WEBHOOK_FIELDS` so Meta sends
       postback button clicks to `/api/v1/webhooks/instagram`!
    2. Centralizes every official Meta interactive messaging limit (20-char
       button titles, max 3 template buttons, 1,000-char payload, 23h max
       follow-up delay inside Meta's 24h window, 5-min safety buffer, Error 230
       consent check, and BOTH window-closed subcodes `2534022` & `2018278`).
    3. Adds `MetaUserConsentRequiredError` (Meta Graph error code 230) so
       follow verification handles missing user consent gracefully!
    4. Extends `InboundEvent` with `postback_payload`, `postback_title`,
       `quick_reply_payload`, and `message_id` (while keeping customer PII out
       of `repr`!).

WHY IT EXISTS:
    Meta policy is Priority #1: every limit and error code lives in one place
    (`meta_constants.py` + `errors.py`) so validation, policy checks, and Meta
    API calls can never drift out of sync!
===============================================================================
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final
from uuid import UUID

# =============================================================================
# PART 1 — UPDATES FOR `app/integrations/meta/meta_constants.py`
# =============================================================================

# REPLACE `INSTAGRAM_WEBHOOK_FIELDS` with:
INSTAGRAM_WEBHOOK_FIELDS: Final[tuple[str, ...]] = (
    "comments",
    "messages",
    "messaging_postbacks",
)

# ADD alongside `EVENT_TYPE_COMMENT` and `EVENT_TYPE_MESSAGE`:
EVENT_TYPE_POSTBACK: Final[str] = "postback"

# ADD official Instagram interactive messaging & policy limits:
MAX_BUTTON_TITLE_LENGTH: Final[int] = 20          # Meta hard limit for Button Template & Quick Replies
MAX_TEMPLATE_BUTTONS: Final[int] = 3              # Meta Button Template supports 1..3 buttons
MAX_QUICK_REPLIES: Final[int] = 13                # Meta Quick Replies supports 1..13 items
MAX_POSTBACK_PAYLOAD_LENGTH: Final[int] = 1000    # Meta postback/quick_reply payload cap

# Safety buffer inside Meta's 24-hour Standard Messaging Window so clock skew
# or queue latency never causes an unexpected Error 10 / 2018278 at 23h59m59s!
MESSAGING_WINDOW_SAFE_BUFFER: Final[timedelta] = timedelta(minutes=5)
MAX_FOLLOWUP_DELAY_MINUTES: Final[int] = 23 * 60  # 1,380 minutes = 23 hours max

# Default wait timeout when waiting for a user to click Opening DM or reply with email
DEFAULT_INTERACTION_WAIT_HOURS: Final[int] = 23

# ADD Meta Graph error code / subcode constants:
ERROR_CODE_USER_CONSENT_REQUIRED: Final[int] = 230
SUBCODE_OUTSIDE_WINDOW_CODES: Final[frozenset[int]] = frozenset(
    {
        2534022,  # Instagram Private Reply / IG window expired
        2018278,  # Standard 24-hour messaging window expired
    }
)


# =============================================================================
# PART 2 — UPDATES FOR `app/integrations/meta/errors.py`
# =============================================================================
# 1. ADD this exception class right after `MetaPermissionError`:
#
#    class MetaUserConsentRequiredError(MetaApiError):
#        """User has not granted messaging profile consent yet (Graph error code 230)."""
#
# 2. In `build_error(...)` in `app/integrations/meta/errors.py`:
#    - Update the window-closed check to catch BOTH 2534022 AND 2018278:
#
#        if (
#            code == c.ERROR_CODE_PERMISSION
#            and subcode in c.SUBCODE_OUTSIDE_WINDOW_CODES
#        ):
#            return MetaWindowClosedError(message, **kw)
#
#    - Add BEFORE the generic `PERMISSION_ERROR_RANGE` (200..299) check so
#      code 230 is NOT swallowed as a generic `MetaPermissionError`!
#
#        if code == c.ERROR_CODE_USER_CONSENT_REQUIRED:
#            return MetaUserConsentRequiredError(message, **kw)


# =============================================================================
# PART 3 — DROP-IN REPLACEMENT FOR `app/integrations/events.py`
# =============================================================================

@dataclass(frozen=True, slots=True)
class InboundEvent:
    """
    Normalized inbound event shared by all messaging platforms.
    PII fields (`text`, `sender_username`, `postback_title`) are excluded from
    `repr` so accidental logging can never leak customer content.
    """

    platform: str
    event_type: str  # e.g. "instagram.comment.created" | "instagram.postback.received" | "instagram.message.received"
    org_id: UUID
    connected_account_id: UUID
    webhook_event_id: UUID
    external_account_id: str  # connected account ID on the external platform
    external_event_id: str    # comment ID / message mid / postback dedupe ID
    sender_id: str | None     # commenter ID or IGSID
    external_event_key: str | None = None  # e.g. "comment:<id>", "postback:<id>", "message:<mid>"
    media_id: str | None = None
    media_product_type: str | None = None  # "FEED" | "REELS" | "AD" | "STORY"
    parent_id: str | None = None           # set when comment is a reply to another comment
    message_id: str | None = None          # DM mid (for messages & postbacks)
    postback_payload: str | None = None    # structured token from Button Template postback
    quick_reply_payload: str | None = None # structured token from Quick Reply tap
    occurred_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    # Customer PII fields excluded from repr so accidental logging never leaks them!
    text: str | None = field(default=None, repr=False)
    sender_username: str | None = field(default=None, repr=False)
    postback_title: str | None = field(default=None, repr=False)
