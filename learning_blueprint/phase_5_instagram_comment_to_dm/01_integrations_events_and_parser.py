"""
===============================================================================
LEARNING BLUEPRINT — PHASE 5, STEP 1
===============================================================================
WHERE TO ADD / UPDATE:
    Part A -> `app/integrations/events.py`
    Part B -> `app/integrations/instagram/webhook_parser.py`

WHAT THIS CODE DOES:
    1. Extends `InboundEvent` with 3 optional backward-compatible fields:
       - `external_event_key`: stable dedupe key (e.g. `"comment:17920001"`)
       - `media_product_type`: `"FEED"`, `"REELS"`, `"AD"`, `"STORY"`, or None
       - `metadata`: safe non-PII dict for platform-specific context
    2. Updates `webhook_parser.to_inbound_event()` to emit canonical trigger
       names (`"instagram.comment.created"` and `"instagram.message.received"`)
       so the Automation Engine's `TriggerRegistry` matches events uniformly
       across Instagram, WhatsApp, and Telegram!

WHY IT EXISTS:
    Previously, `webhook_parser.py` set `event_type = "comment"`, whereas the
    multi-platform Trigger Registry uses namespaced trigger names like
    `"instagram.comment.created"` (so Instagram, WhatsApp, and Telegram never
    collide on generic names like `"message"`!).
===============================================================================
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.integrations.meta import meta_constants as c


# =============================================================================
# PART A — Replace `app/integrations/events.py` with this clean extended class
# =============================================================================
@dataclass(frozen=True, slots=True)
class InboundEvent:
    platform: str
    event_type: str  # canonical trigger name, e.g. "instagram.comment.created"
    org_id: UUID
    connected_account_id: UUID
    webhook_event_id: UUID
    external_account_id: str  # connected account ID on the external platform
    external_event_id: str  # comment ID / message ID
    sender_id: str | None
    external_event_key: str | None = None  # stable dedupe key, e.g. "comment:<id>"
    media_id: str | None = None
    media_product_type: str | None = None  # "FEED" | "REELS" | "AD" | "STORY"
    parent_id: str | None = None  # set when comment is a reply to another comment
    occurred_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    # Customer PII fields excluded from repr so accidental logging never leaks them!
    text: str | None = field(default=None, repr=False)
    sender_username: str | None = field(default=None, repr=False)


# =============================================================================
# PART B — Update `to_inbound_event()` in `app/integrations/instagram/webhook_parser.py`
# =============================================================================
def _as_str(value: Any) -> str | None:
    return str(value) if value is not None else None


def _from_epoch(value: Any, *, millis: bool) -> datetime | None:
    if not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(value / 1000 if millis else value, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def to_inbound_event(
    *,
    event_type: str,
    external_account_id: str,
    external_event_id: str,
    payload: dict[str, Any],
    org_id: UUID,
    connected_account_id: UUID,
    webhook_event_id: UUID,
) -> InboundEvent | None:
    """Convert one stored `webhook_events` row into a normalized `InboundEvent`."""
    if event_type in (c.EVENT_TYPE_COMMENT, "instagram.comment.created"):
        value = payload.get("value") or {}
        sender = value.get("from") or {}
        sender_id = _as_str(sender.get("id"))
        if sender_id == external_account_id:
            return None  # Ignore the business account's own comment/reply!

        media = value.get("media") or {}
        return InboundEvent(
            platform=c.PLATFORM_INSTAGRAM,
            event_type="instagram.comment.created",
            org_id=org_id,
            connected_account_id=connected_account_id,
            webhook_event_id=webhook_event_id,
            external_account_id=external_account_id,
            external_event_id=external_event_id,
            external_event_key=f"comment:{external_event_id}",
            sender_id=sender_id,
            sender_username=_as_str(sender.get("username")),
            text=value.get("text"),
            media_id=_as_str(media.get("id")),
            media_product_type=_as_str(media.get("media_product_type")),
            parent_id=_as_str(value.get("parent_id")),
            occurred_at=_from_epoch(payload.get("time"), millis=False),
        )

    if event_type in (c.EVENT_TYPE_MESSAGE, "instagram.message.received"):
        item = payload.get("item") or {}
        message = item.get("message") or {}
        sender_id = _as_str((item.get("sender") or {}).get("id"))
        if message.get("is_echo") or sender_id == external_account_id:
            return None  # Ignore outbound echo messages.

        return InboundEvent(
            platform=c.PLATFORM_INSTAGRAM,
            event_type="instagram.message.received",
            org_id=org_id,
            connected_account_id=connected_account_id,
            webhook_event_id=webhook_event_id,
            external_account_id=external_account_id,
            external_event_id=external_event_id,
            external_event_key=f"message:{external_event_id}",
            sender_id=sender_id,
            text=message.get("text"),
            occurred_at=_from_epoch(item.get("timestamp"), millis=True),
        )

    return None
