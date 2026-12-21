"""
===============================================================================
LEARNING BLUEPRINT — PHASE 3, STEP 1
===============================================================================
WHERE TO ADD:
    app/modules/automations/policies.py

WHAT THIS CODE DOES:
    1. Enforces legal automation status transitions (`draft`, `active`, `paused`,
       `disabled`, `archived`) — mirrors `app/modules/connected_accounts/policies.py`.
    2. Maps each platform to its billing entitlement feature code for active
       automations (so we NEVER hardcode plan names or Instagram checks inside
       the shared automation service!).

WHY IT EXISTS:
    Keeping state transitions in one small policy module prevents routers or
    services from inventing conflicting status rules (e.g., accidentally
    activating an archived/deleted automation).
===============================================================================
"""

from __future__ import annotations

from app.core.enum.platform import Platform
from app.core.exceptions import InvalidStateTransitionException
from app.modules.automations.enums import AutomationStatus

_ALLOWED_TRANSITIONS: dict[AutomationStatus, frozenset[AutomationStatus]] = {
    AutomationStatus.DRAFT: frozenset(
        {
            AutomationStatus.ACTIVE,
            AutomationStatus.ARCHIVED,
        }
    ),
    AutomationStatus.ACTIVE: frozenset(
        {
            AutomationStatus.PAUSED,
            AutomationStatus.DISABLED,
            AutomationStatus.ARCHIVED,
        }
    ),
    AutomationStatus.PAUSED: frozenset(
        {
            AutomationStatus.ACTIVE,
            AutomationStatus.DISABLED,
            AutomationStatus.ARCHIVED,
        }
    ),
    AutomationStatus.DISABLED: frozenset(
        {
            AutomationStatus.PAUSED,
            AutomationStatus.ARCHIVED,
        }
    ),
    AutomationStatus.ARCHIVED: frozenset(),
}

# Maps platform -> billing static-limit feature code in `features` table.
# When WhatsApp / Telegram launch, add their feature codes here (e.g. "wa.automations_active").
ACTIVE_AUTOMATION_FEATURE_BY_PLATFORM: dict[str, str] = {
    Platform.INSTAGRAM.value: "ig.automations_active",
}


def validate_status_transition(
    current: AutomationStatus,
    target: AutomationStatus,
) -> None:
    """Raise 409 InvalidStateTransitionException if current -> target is disallowed."""
    if current is target:
        return
    allowed = _ALLOWED_TRANSITIONS.get(current, frozenset())
    if target not in allowed:
        raise InvalidStateTransitionException(
            f"Cannot transition automation from '{current.value}' to '{target.value}'"
        )


def active_automation_feature_code(platform: str) -> str | None:
    """Return the billing static-limit feature code governing active automations on `platform`."""
    return ACTIVE_AUTOMATION_FEATURE_BY_PLATFORM.get(platform.strip().lower())
