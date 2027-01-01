"""
Normalized inbound event shared by all messaging platforms.

Each integration (Instagram now; WhatsApp, Telegram later) converts its raw
webhook payload into an ``InboundEvent``. The automation engine and its
templates only ever see this type, never platform payloads.

``text``, ``sender_username``, and ``postback_title`` are customer data: they
are excluded from ``repr`` so an accidental log line cannot leak them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID


@dataclass(frozen=True, slots=True)
class InboundEvent:
    platform: str
    event_type: str  # e.g. "instagram.comment.created" | "instagram.postback.received" | "instagram.message.received"
    org_id: UUID
    connected_account_id: UUID
    webhook_event_id: UUID
    external_account_id: str  # connected account ID on the external platform
    external_event_id: str  # comment ID / message mid / postback dedupe ID
    sender_id: str | None
    external_event_key: str | None = None  # stable dedupe key, e.g. "comment:<id>"
    media_id: str | None = None
    media_product_type: str | None = None  # "FEED" | "REELS" | "AD" | "STORY"
    parent_id: str | None = None  # set when comment is a reply to another comment
    message_id: str | None = None  # DM mid (for messages & postbacks)
    postback_payload: str | None = None  # structured token from Button Template postback
    quick_reply_payload: str | None = None  # structured token from Quick Reply tap
    occurred_at: datetime | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    # Customer PII fields excluded from repr so accidental logging never leaks them!
    text: str | None = field(default=None, repr=False)
    sender_username: str | None = field(default=None, repr=False)
    postback_title: str | None = field(default=None, repr=False)
