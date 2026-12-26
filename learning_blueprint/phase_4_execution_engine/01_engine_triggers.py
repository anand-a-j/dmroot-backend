"""
===============================================================================
LEARNING BLUEPRINT — PHASE 4, STEP 1
===============================================================================
WHERE TO ADD:
    app/modules/automations/engine/triggers.py
    (Also create an empty file: app/modules/automations/engine/__init__.py)

WHAT THIS CODE DOES:
    Defines the Trigger abstraction and `TriggerRegistry`:
      - `TriggerContext`: carries the normalized `InboundEvent` plus any
        optional API-hydrated context (for example, fetching missing `media_id`
        via `GET /{comment_id}` if Meta omitted it in a webhook!).
      - `TriggerHandler` (ABC): implemented once per trigger type (e.g.,
        `instagram.comment.created` in Phase 5; `instagram.story.reply` in Phase 6).
      - `TriggerRegistry`: maps canonical `trigger_type` -> `TriggerHandler`.

WHY IT EXISTS:
    Different platforms have different trigger specifics (comment media scope,
    story expiry, Telegram command parsing). Putting trigger specifics behind
    `TriggerHandler` keeps `AutomationExecutor` 100% platform-agnostic!
===============================================================================
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from app.integrations.events import InboundEvent
from app.modules.automations.capabilities import AccountCapabilityContext


@dataclass(frozen=True, slots=True)
class TriggerContext:
    """
    Normalized context passed into condition evaluators and action handlers.
    `hydrated_fields` allows a trigger to fill in fields omitted by a webhook
    (e.g., `media_id` fetched via Graph API) without mutating `InboundEvent`.
    """

    event: InboundEvent
    account: AccountCapabilityContext
    hydrated_fields: dict[str, Any] = field(default_factory=dict)

    @property
    def media_id(self) -> str | None:
        return self.hydrated_fields.get("media_id") or self.event.media_id

    @property
    def text(self) -> str | None:
        if "text" in self.hydrated_fields:
            return self.hydrated_fields["text"]
        return self.event.text

    @property
    def parent_id(self) -> str | None:
        return self.hydrated_fields.get("parent_id") or self.event.parent_id


class TriggerHandler(ABC):
    """Base interface implemented by every platform trigger plugin."""

    trigger_type: str  # e.g. "instagram.comment.created"
    platform: str  # e.g. "instagram"

    def matches_event(self, event: InboundEvent) -> bool:
        """Return True if this trigger handles the incoming normalized event."""
        return (
            event.platform == self.platform
            and event.event_type == self.trigger_type
        )

    async def prepare_context(
        self,
        event: InboundEvent,
        account: AccountCapabilityContext,
        *,
        needs_media_hydration: bool = False,
    ) -> TriggerContext:
        """
        Optionally enrich missing webhook fields using the platform API.
        Default implementation simply wraps event + account with no API calls.
        """
        return TriggerContext(event=event, account=account)

    def extract_target_id(self, event: InboundEvent) -> str | None:
        """Return the primary provider object ID (e.g. comment_id) for audit/dedupe."""
        return event.external_event_id

    def is_specific_match(
        self,
        automation_config: dict[str, Any],
        context: TriggerContext,
    ) -> bool:
        """
        Used to rank more specific automations (e.g., targeting Reel X) ahead
        of catch-all automations (e.g., targeting all_media) before applying
        `stop_other_automations`.
        """
        return False


class TriggerRegistry:
    def __init__(self) -> None:
        self._handlers: dict[str, TriggerHandler] = {}

    def register(self, handler: TriggerHandler) -> None:
        key = handler.trigger_type.strip().lower()
        existing = self._handlers.get(key)
        if existing is not None and type(existing) is not type(handler):
            raise ValueError(
                f"Conflicting trigger handler already registered for '{key}'"
            )
        self._handlers[key] = handler

    def find(self, trigger_type: str) -> TriggerHandler | None:
        return self._handlers.get(trigger_type.strip().lower())

    def list_triggers(self) -> list[str]:
        return sorted(self._handlers.keys())


trigger_registry = TriggerRegistry()
