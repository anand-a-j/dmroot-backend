"""
The seam between webhook handling and automations.

The webhook layer ends here. It hands every normalized ``InboundEvent`` to
whatever handlers are registered. Today there are none, so the event is just
recorded as processed. When the automation engine is built it registers one
handler at startup, and the engine decides which automation template
(comment-to-DM now; more templates and custom automations later) reacts:

    from app.modules.webhooks.dispatcher import register_event_handler
    register_event_handler(automation_engine.handle_event)

Handlers must be idempotent: the same event can be delivered more than once
(task redelivery, worker crash). Exceptions make the event retry, then
dead-letter after WEBHOOK_MAX_ATTEMPTS. A handler that hits a permanent
problem raises ``PermanentEventError`` to skip the retries.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from uuid import UUID

from app.integrations.events import InboundEvent

logger = logging.getLogger(__name__)

EventHandler = Callable[[InboundEvent], Awaitable[list[UUID]]]

_handlers: list[EventHandler] = []


class PermanentEventError(Exception):
    """Raise from a handler when retrying cannot help."""


def register_event_handler(handler: EventHandler) -> None:
    if handler not in _handlers:
        _handlers.append(handler)


async def dispatch_inbound_event(event: InboundEvent) -> None:
    # Never log event.text or usernames. IDs only.
    logger.info(
        "inbound_event_dispatched",
        extra={
            "platform": event.platform,
            "event_type": event.event_type,
            "webhook_event_id": str(event.webhook_event_id),
            "handlers": len(_handlers),
        },
    )
    for handler in _handlers:
        await handler(event)
