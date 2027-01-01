"""
Meta platform constants (Instagram now; Other Platform can reuse this package later).

Nothing here is secret. Secret or environment-specific values (app IDs, app
secrets, verify token, redirect URI, config ID, Graph API version override)
live in .env and are loaded by app/core/config.py.

Every number that Meta can change (limits, windows, scopes) is kept here so a
policy change is a one-line edit.

Last reviewed against Meta docs: 2026-11-27.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from typing import Final


# Login setups
class InstagramLoginSetup(str, Enum):
    """Which Meta API setup a connected account was authorized through."""

    UNIFIED = "unified"
    INSTAGRAM_LOGIN = "instagram_login"


# Graph API and OAuth endpoints
# Default only. Override with META_GRAPH_API_VERSION in .env.
# TODO: Verify against Meta's changelog before pinning for production.
DEFAULT_GRAPH_API_VERSION: Final[str] = "v27.0"

FACEBOOK_GRAPH_BASE_URL: Final[str] = "https://graph.facebook.com"
INSTAGRAM_GRAPH_BASE_URL: Final[str] = "https://graph.instagram.com"


# Instagram Login (Business Login for Instagram
INSTAGRAM_OAUTH_AUTHORIZE_URL: Final[str] = "https://www.instagram.com/oauth/authorize"
INSTAGRAM_OAUTH_TOKEN_URL: Final[str] = "https://api.instagram.com/oauth/access_token"


# Unified Login (Facebook Login for Business). Format with the Graph version.
FACEBOOK_OAUTH_DIALOG_URL_TEMPLATE: Final[str] = (
    "https://www.facebook.com/{version}/dialog/oauth"
)


# Permissions / scopes (MVP: comments + messages only, no publishing/insights)
INSTAGRAM_LOGIN_SCOPES: Final[tuple[str, ...]] = (
    "instagram_business_basic",
    "instagram_business_manage_comments",
    "instagram_business_manage_messages",
)


# Unified Login sends config_id instead of a scope list in the authorize URL.
# These are the permissions we expect the configuration to have granted; they
# TODO: are used to validate the grant after the callback. Provisional: confirm
# against the configuration created in the Meta dashboard.
UNIFIED_LOGIN_REQUIRED_PERMISSIONS: Final[tuple[str, ...]] = (
    "instagram_basic",
    "instagram_manage_comments",
    "instagram_manage_messages",
)


# Webhooks
# --------------------

# (Later can add additional fields for automations)
INSTAGRAM_WEBHOOK_FIELDS: Final[tuple[str, ...]] = (
    "comments",
    "messages",
    "messaging_postbacks",
)

WEBHOOK_SIGNATURE_HEADER: Final[str] = "X-Hub-Signature-256"
WEBHOOK_SIGNATURE_PREFIX: Final[str] = "sha256="


# Messaging windows
# --------------------

# A private reply to a comment must be sent within 7 days of the comment.
# Only one private reply is allowed per comment.
PRIVATE_REPLY_WINDOW: Final[timedelta] = timedelta(days=7)


# After the person replies to a message, further messages are allowed within
# this standard messaging window.
MESSAGING_WINDOW: Final[timedelta] = timedelta(hours=24)
# Safety buffer inside Meta's 24-hour Standard Messaging Window to prevent clock-skew rejections.
MESSAGING_WINDOW_SAFE_BUFFER: Final[timedelta] = timedelta(minutes=5)
MAX_FOLLOWUP_DELAY_MINUTES: Final[int] = 23 * 60  # 1,380 minutes = 23 hours max
DEFAULT_INTERACTION_WAIT_HOURS: Final[int] = 23


# OAuth state (CSRF protection for the connect flow)
OAUTH_STATE_TTL_SECONDS: Final[int] = 600  # 10 minutes
OAUTH_STATE_REDIS_PREFIX: Final[str] = "oauth:state:"


# Rate limits (per Instagram professional account)
# We enforce a fraction of Meta's published limit to leave headroom for clock
# skew, retries, and other calls made by the same account.
RATE_LIMIT_SAFETY_FACTOR: Final[float] = 0.9


@dataclass(frozen=True, slots=True)
class RateLimit:
    """A fixed-window style limit: at most ``max_calls`` per ``window_seconds``."""

    max_calls: int
    window_seconds: int

    def with_headroom(self, factor: float = RATE_LIMIT_SAFETY_FACTOR) -> RateLimit:
        """Return the limit we actually enforce (never below 1 call)."""
        return RateLimit(max(1, int(self.max_calls * factor)), self.window_seconds)


# TODO: Values below are Meta's documented limits. Edit here if Meta changes them.
PRIVATE_REPLY_POST_LIMIT: Final[RateLimit] = RateLimit(
    max_calls=750, window_seconds=3600
)
SEND_TEXT_LIMIT: Final[RateLimit] = RateLimit(max_calls=100, window_seconds=1)
SEND_MEDIA_LIMIT: Final[RateLimit] = RateLimit(max_calls=10, window_seconds=1)
CONVERSATIONS_LIMIT: Final[RateLimit] = RateLimit(max_calls=2, window_seconds=1)


# Platform and event names
# Must equal the Instagram value in Platform Enum.
PLATFORM_INSTAGRAM: Final[str] = "instagram"

EVENT_TYPE_COMMENT: Final[str] = "comment"
EVENT_TYPE_MESSAGE: Final[str] = "message"
EVENT_TYPE_POSTBACK: Final[str] = "postback"


# HTTP client
HTTP_TIMEOUT_SECONDS: Final[float] = 15.0
HTTP_CONNECT_TIMEOUT_SECONDS: Final[float] = 5.0


# Meta error codes (see Messenger Platform "Common Error Codes")
ERROR_CODE_TOKEN_INVALID: Final[int] = 190
ERROR_CODE_PERMISSION: Final[int] = 10
ERROR_CODE_OWNER_DISABLED: Final[int] = 200
ERROR_CODE_USER_CONSENT_REQUIRED: Final[int] = 230
PERMISSION_ERROR_RANGE: Final[tuple[int, int]] = (200, 299)
RATE_LIMIT_ERROR_CODES: Final[frozenset[int]] = frozenset({4, 17, 32, 613, 80002})
TRANSIENT_ERROR_CODES: Final[frozenset[int]] = frozenset({1, 2})
SUBCODE_OUTSIDE_WINDOW: Final[int] = 2534022
SUBCODE_OUTSIDE_WINDOW_CODES: Final[frozenset[int]] = frozenset({2534022, 2018278})
SUBCODE_OWNER_DISABLED_DMS: Final[int] = 2534041
DEFAULT_RATE_LIMIT_RETRY_SECONDS: Final[int] = 60


# Interactive messaging limits (Meta official Button Template & Quick Replies rules)
MAX_MESSAGE_TEXT_LENGTH: Final[int] = 800
MAX_BUTTON_TITLE_LENGTH: Final[int] = 20
MAX_TEMPLATE_BUTTONS: Final[int] = 3
MAX_QUICK_REPLIES: Final[int] = 13
MAX_POSTBACK_PAYLOAD_LENGTH: Final[int] = 1000


# When Meta's usage headers report this much of the quota used, pause sending
# for that account for USAGE_BACKOFF_SECONDS.
USAGE_BACKOFF_THRESHOLD_PERCENT: Final[int] = 80
USAGE_BACKOFF_SECONDS: Final[int] = 60


# Token lifecycle (Instagram Login tokens: 60 days, refresh needs age >= 24h)
TOKEN_REFRESH_MIN_AGE: Final[timedelta] = timedelta(hours=24)
TOKEN_REFRESH_LEAD_TIME: Final[timedelta] = timedelta(days=10)
TOKEN_BATCH_SIZE: Final[int] = 100



# Webhooks and background processing
MAX_WEBHOOK_BODY_BYTES: Final[int] = 1_000_000
WEBHOOK_QUEUE: Final[str] = "webhooks"
TASK_PROCESS_WEBHOOK_EVENT: Final[str] = "webhooks.process_event"

WEBHOOK_MAX_ATTEMPTS: Final[int] = 4
WEBHOOK_PROCESSING_LEASE: Final[timedelta] = timedelta(minutes=5)
WEBHOOK_RETRY_BASE_SECONDS: Final[int] = 15
WEBHOOK_RETRY_MAX_SECONDS: Final[int] = 300
WEBHOOK_TASK_TIMEOUT_SECONDS: Final[int] = 25
WEBHOOK_TASK_HARD_TIME_LIMIT_SECONDS: Final[int] = 60
WEBHOOK_STALE_RECEIVED_AFTER: Final[timedelta] = timedelta(minutes=2)
WEBHOOK_STALE_FAILED_AFTER: Final[timedelta] = timedelta(minutes=15)
WEBHOOK_REQUEUE_BATCH_SIZE: Final[int] = 200
WEBHOOK_EVENT_RETENTION_DAYS: Final[int] = 30