"""
===============================================================================
PHASE 5.7B — STEP 7: INSTAGRAM WEBHOOK PARSER v2 (Comments + Postbacks + DMs)
===============================================================================

WHERE TO UPDATE:
    Drop-in replacement for `app/integrations/instagram/webhook_parser.py`

WHAT THIS CODE DOES:
    Upgrades `split_instagram_payload()` and `to_inbound_event()` to parse ALL
    3 Instagram webhook event types needed for Phase 5.7:
      1. `entry[].changes[]` (`field == "comments"`)
         -> `event_type = "instagram.comment.created"`
      2. `entry[].messaging[]` with `postback` (Button Template clicks!)
         -> `event_type = "instagram.postback.received"`
      3. `entry[].messaging[]` with `message` (Text replies + Quick Reply taps!)
         -> `event_type = "instagram.message.received"`

META SAFETY & EDGE CASES HANDLED:
    - Ignores `message.is_echo == True` (outbound messages sent BY DMRoot itself!).
    - Ignores `message.is_deleted == True` / `is_unsupported == True`.
    - Ignores own-account comments & messages (`sender_id == external_account_id`).
    - Ignores read receipts (`read`), delivery receipts (`delivery`), reactions
      (`reaction`) so they never wake waiting executions!
    - Deterministic `dedupe_key` even if a `postback` payload omits `mid`
      (uses SHA-256 of `sender:timestamp:payload` as fallback so duplicate
      deliveries are still deduplicated cleanly!).

WHY IT EXISTS:
    Without parsing `entry[].messaging[]`, clicking the Opening DM button,
    clicking *"I'm Following — Check Again"*, or typing an email reply would
    be silently ignored!
===============================================================================
"""

from __future__ import annotations

import hashlib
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
    """
    Split a raw Meta Instagram webhook batch into normalized single `RawEvent`s.
    Supports:
      - `changes[]` with `field == "comments"`
      - `messaging[]` with `postback` (messaging_postbacks)
      - `messaging[]` with `message` (messages & quick_reply taps)
    """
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

        # 1. Comment events (`changes[]`)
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

        # 2. Direct messaging & interactive postback events (`messaging[]`)
        for item in _as_list(entry.get("messaging")):
            if not isinstance(item, dict):
                continue

            sender_id = _as_str((item.get("sender") or {}).get("id"))
            if not sender_id or sender_id == account_id:
                continue  # Ignore our own outbound messages / echoes early.

            # 2a. Postback button click (`messaging_postbacks`)
            postback = item.get("postback")
            if isinstance(postback, dict) and postback.get("payload"):
                mid = _as_str(postback.get("mid"))
                if mid:
                    dedupe_id = mid
                else:
                    # Fallback deterministic ID if Meta omits `postback.mid`
                    raw_sig = f"{sender_id}:{item.get('timestamp')}:{postback.get('payload')}"
                    dedupe_id = hashlib.sha256(raw_sig.encode("utf-8")).hexdigest()[:32]

                events.append(
                    RawEvent(
                        platform=c.PLATFORM_INSTAGRAM,
                        external_account_id=account_id,
                        event_type=getattr(c, "EVENT_TYPE_POSTBACK", "postback"),
                        dedupe_key=f"postback:{dedupe_id}",
                        payload={
                            "entry_id": account_id,
                            "time": entry.get("time"),
                            "item": item,
                        },
                    )
                )
                continue

            # 2b. Incoming DM text or Quick Reply tap (`messages`)
            message = item.get("message")
            if isinstance(message, dict):
                if message.get("is_echo") or message.get("is_deleted"):
                    continue
                mid = _as_str(message.get("mid"))
                if not mid:
                    continue
                # Ignore empty non-text, non-quick-reply notifications (e.g. unsupported stickers)
                has_text = bool(message.get("text"))
                has_qr = isinstance(message.get("quick_reply"), dict) and bool(
                    message["quick_reply"].get("payload")
                )
                if not has_text and not has_qr:
                    continue

                events.append(
                    RawEvent(
                        platform=c.PLATFORM_INSTAGRAM,
                        external_account_id=account_id,
                        event_type=c.EVENT_TYPE_MESSAGE,
                        dedupe_key=f"message:{mid}",
                        payload={
                            "entry_id": account_id,
                            "time": entry.get("time"),
                            "item": item,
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

    postback_type = getattr(c, "EVENT_TYPE_POSTBACK", "postback")
    if event_type in (postback_type, "instagram.postback.received"):
        item = payload.get("item") or {}
        postback = item.get("postback") or {}
        sender_id = _as_str((item.get("sender") or {}).get("id"))
        if not sender_id or sender_id == external_account_id:
            return None

        pb_payload = _as_str(postback.get("payload"))
        if not pb_payload:
            return None

        return InboundEvent(
            platform=c.PLATFORM_INSTAGRAM,
            event_type="instagram.postback.received",
            org_id=org_id,
            connected_account_id=connected_account_id,
            webhook_event_id=webhook_event_id,
            external_account_id=external_account_id,
            external_event_id=external_event_id,
            external_event_key=f"postback:{external_event_id}",
            sender_id=sender_id,
            message_id=_as_str(postback.get("mid")),
            postback_payload=pb_payload,
            postback_title=_as_str(postback.get("title")),
            occurred_at=_from_epoch_auto(item.get("timestamp") or payload.get("time")),
        )

    if event_type in (c.EVENT_TYPE_MESSAGE, "instagram.message.received"):
        item = payload.get("item") or {}
        message = item.get("message") or {}
        sender_id = _as_str((item.get("sender") or {}).get("id"))
        if message.get("is_echo") or message.get("is_deleted") or sender_id == external_account_id:
            return None

        qr = message.get("quick_reply") if isinstance(message.get("quick_reply"), dict) else {}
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
            message_id=_as_str(message.get("mid")),
            text=message.get("text"),
            quick_reply_payload=_as_str(qr.get("payload")),
            occurred_at=_from_epoch_auto(item.get("timestamp") or payload.get("time")),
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


def _from_epoch_auto(value: Any) -> datetime | None:
    """Handle both Unix seconds (10 digits) and Unix milliseconds (13 digits)."""
    if not isinstance(value, (int, float)):
        return None
    return _from_epoch(value, millis=(value > 10_000_000_000))
