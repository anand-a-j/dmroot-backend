"""
===============================================================================
LEARNING BLUEPRINT — PHASE 4, STEP 3
===============================================================================
WHERE TO ADD:
    app/modules/automations/engine/actions.py

WHAT THIS CODE DOES:
    Defines the Action execution interface and `ActionRegistry`:
      - `ActionOutcomeStatus`: cleanly separates the 5 real-world outcomes of
        an external API call:
          * `SUCCEEDED`        -> confirmed by provider (store provider ref ID)
          * `SKIPPED`          -> intentionally skipped (e.g., frequency cap hit)
          * `FAILED_PERMANENT` -> retrying will never help (bad permission, expired window)
          * `FAILED_RETRYABLE` -> transient backoff (rate limit 429; retry after countdown)
          * `NEEDS_ATTENTION`  -> AMBIGUOUS external outcome (timeout/5xx where Meta
                                  may have already sent the DM — NEVER blindly retry!)
      - `ActionExecutionContext`: everything an action handler needs (never leaks
        raw secrets; action handler fetches/decrypts token strictly when calling API).
      - `ActionHandler` (ABC) & `ActionRegistry`.

WHY IT EXISTS:
    Makes the step runner 100% platform-agnostic and enforces honest failure
    classification instead of naively retrying every exception and double-DMing users!
===============================================================================
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from uuid import UUID

from app.modules.automations.engine.triggers import TriggerContext


class ActionOutcomeStatus(StrEnum):
    SUCCEEDED = "succeeded"
    SKIPPED = "skipped"
    FAILED_PERMANENT = "failed_permanent"
    FAILED_RETRYABLE = "failed_retryable"
    NEEDS_ATTENTION = "needs_attention"


@dataclass(frozen=True, slots=True)
class ActionExecutionContext:
    org_id: UUID
    automation_id: UUID
    execution_id: UUID
    step_id: str
    step_idempotency_key: str
    trigger_context: TriggerContext
    step_config: dict[str, Any]
    correlation_id: str | None = None


@dataclass(frozen=True, slots=True)
class ActionResult:
    status: ActionOutcomeStatus
    provider_reference_id: str | None = None
    usage_reservation_id: UUID | None = None
    retry_after_seconds: float | None = None
    error_code: str | None = None
    error_message: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class ActionHandler(ABC):
    """Base interface implemented by every platform action (Instagram, WhatsApp, Telegram)."""

    action_type: str  # e.g. "instagram.private_comment_reply"
    platform: str  # e.g. "instagram"
    required_capabilities: tuple[str, ...] = ()

    @abstractmethod
    async def execute(self, ctx: ActionExecutionContext) -> ActionResult:
        """Execute one external or internal automation action safely."""


class ActionRegistry:
    def __init__(self) -> None:
        self._handlers: dict[str, ActionHandler] = {}

    def register(self, handler: ActionHandler) -> None:
        key = handler.action_type.strip().lower()
        existing = self._handlers.get(key)
        if existing is not None and type(existing) is not type(handler):
            raise ValueError(
                f"Conflicting action handler already registered for '{key}'"
            )
        self._handlers[key] = handler

    def get(self, action_type: str) -> ActionHandler:
        key = action_type.strip().lower()
        handler = self._handlers.get(key)
        if handler is None:
            raise ValueError(f"Action handler '{action_type}' is not registered")
        return handler

    def list_actions(self) -> list[str]:
        return sorted(self._handlers.keys())


action_registry = ActionRegistry()
