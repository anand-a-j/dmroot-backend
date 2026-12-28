"""
Instagram webhook payloads -> per-event records -> normalized InboundEvent.

Two steps, on purpose:

1. ``split_instagram_payload``: at receive time. Cuts one webhook body into
   single events, each with a stable dedupe key. Unsupported fields (reactions,
   postbacks, read receipts, live comments) are ignored.
2. ``to_inbound_event``: at processing time, from the stored single event.
   Returns None for events we must not act on (our own comments, echoes).

Payload shapes follow Meta's Instagram webhook docs; confirm against the real
payloads captured during development (see docs/instagram-testing-pending.md).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.integrations.events import InboundEvent
from app.integrations.meta import meta_constants as c


@dataclass(frozen=True, slots=True)
class RawEvent:
    platform: str
    external_account_id: str
    event_type: str
    dedupe_key: str
    payload: dict[str, Any]


def split_instagram_payload(body: dict[str, Any]) -> list[RawEvent]:
    if body.get("object") != "instagram":
        return []
    entries = body.get("entry")
    if not isinstance(entries, list):
        return []

    events: list[RawEvent] = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        account_id = str(entry["id"])

        for change in _as_list(entry.get("changes")):
            if not isinstance(change, dict) or change.get("field") != "comments":
                continue
            value = change.get("value")
            if not isinstance(value, dict) or not value.get("id"):
                continue
            events.append(
                RawEvent(
                    platform=c.PLATFORM_INSTAGRAM,
                    external_account_id=account_id,
                    event_type=c.EVENT_TYPE_COMMENT,
                    dedupe_key=f"comment:{value['id']}",
                    payload={
                        "entry_id": account_id,
                        "time": entry.get("time"),
                        "value": value,
                    },
                )
            )
    return events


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


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _as_str(value: Any) -> str | None:
    return str(value) if value is not None else None


def _from_epoch(value: Any, *, millis: bool) -> datetime | None:
    if not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(value / 1000 if millis else value, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
