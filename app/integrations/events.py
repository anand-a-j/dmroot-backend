"""
Normalized inbound event shared by all messaging platforms.

Each integration (Instagram now; WhatsApp, Telegram later) converts its raw
webhook payload into an ``InboundEvent``. The automation engine and its
templates only ever see this type, never platform payloads.

``text`` and ``sender_username`` are customer data: they are excluded from
``repr`` so an accidental log line cannot leak them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID


@dataclass(frozen=True, slots=True)
class InboundEvent:
    platform: str
    event_type: str  # "comment" | "message"
    org_id: UUID
    connected_account_id: UUID
    webhook_event_id: UUID
    external_account_id: str  # connected accounts ID on the platform
    external_event_id: str  # comment ID / message ID
    sender_id: str | None
    media_id: str | None = None  # post/reel a comment belongs to
    parent_id: str | None = None  # set when a comment is a reply to another comment
    occurred_at: datetime | None = None
    text: str | None = field(default=None, repr=False)
    sender_username: str | None = field(default=None, repr=False)
