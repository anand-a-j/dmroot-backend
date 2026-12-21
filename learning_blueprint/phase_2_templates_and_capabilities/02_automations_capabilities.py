"""
===============================================================================
LEARNING BLUEPRINT — PHASE 2, STEP 2
===============================================================================
WHERE TO ADD:
    app/modules/automations/capabilities.py

WHAT THIS CODE DOES:
    Defines the platform-agnostic capability & eligibility contract:
      - `AccountCapabilityContext`: safe snapshot of a connected account's
        status, auth flow, granted scopes, token expiry, and webhook state
        (NEVER contains access tokens!).
      - `CapabilityRequirement`: metadata describing a platform capability
        and any official API restriction.
      - `EligibilityCheckResult`: structured allow/deny outcome with clear
        error codes, missing permissions, and unsupported feature explanations.
      - `PlatformPolicyEvaluator` (ABC): interface each platform implements
        (Instagram now; WhatsApp and Telegram later).
      - `PlatformPolicyRegistry`: lookup registry keyed by platform name.

WHY IT EXISTS:
    Section 8 & 17 mandate a capability-aware, platform-specific policy layer:
      - Never hardcode Meta/Instagram permission names inside `automations/`.
      - Never silently skip an unsupported feature; always return a clear,
        structured explanation of WHY an account cannot run a template/action.

-------------------------------------------------------------------------------
PREREQUISITE HELPER TO ADD IN `app/modules/connected_accounts/repository.py`:

Add this tenant-scoped query so Phase 2 & Phase 3 services can load
`AccountCapabilityContext` WITHOUT ever touching `access_token_encrypted`:

async def get_capability_context(
    db: DBExecutor,
    *,
    org_id: UUID,
    account_id: UUID,
) -> asyncpg.Record | None:
    '''
    Load account connection metadata needed for platform policy & capability
    checks. Never selects access_token_encrypted.
    '''
    return await db.fetchrow(
        '''
        SELECT
            id,
            org_id,
            platform,
            platform_account_id,
            status,
            auth_flow,
            token_type,
            token_expires_at,
            granted_permissions,
            webhook_subscribed_at
        FROM connected_accounts
        WHERE id = $1
          AND org_id = $2
        ''',
        account_id,
        org_id,
    )
===============================================================================
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

from app.core.exceptions import BadRequestException
from app.modules.automations.enums import CapabilityStatus


@dataclass(frozen=True, slots=True)
class AccountCapabilityContext:
    """
    Read-only snapshot of a connected account's operational readiness.
    Deliberately excludes encrypted/plaintext tokens so policy code can never leak secrets.
    """

    account_id: UUID
    org_id: UUID
    platform: str
    platform_account_id: str
    status: str  # "active" | "expired" | "disconnected"
    auth_flow: str  # e.g. "instagram_login" | "unified"
    token_type: str
    token_expires_at: datetime | None
    granted_permissions: tuple[str, ...]
    webhook_subscribed_at: datetime | None

    @classmethod
    def from_record(cls, row: Mapping[str, Any]) -> "AccountCapabilityContext":
        raw_perms = row.get("granted_permissions") or ()
        return cls(
            account_id=row["id"],
            org_id=row["org_id"],
            platform=str(row["platform"]),
            platform_account_id=str(row["platform_account_id"]),
            status=str(row["status"]),
            auth_flow=str(row["auth_flow"]),
            token_type=str(row["token_type"]),
            token_expires_at=row.get("token_expires_at"),
            granted_permissions=tuple(str(p) for p in raw_perms),
            webhook_subscribed_at=row.get("webhook_subscribed_at"),
        )


@dataclass(frozen=True, slots=True)
class CapabilityRequirement:
    """Describes one platform capability and its official API status."""

    code: str
    name: str
    description: str
    status: CapabilityStatus
    restriction_note: str | None = None


@dataclass(frozen=True, slots=True)
class EligibilityReason:
    """Structured explanation returned when a capability or policy check fails."""

    code: str
    message: str
    capability: str | None = None


@dataclass(frozen=True, slots=True)
class EligibilityCheckResult:
    """Authoritative yes/no decision from a platform policy evaluator."""

    is_eligible: bool
    reasons: tuple[EligibilityReason, ...] = ()
    missing_permissions: tuple[str, ...] = ()
    unsupported_capabilities: tuple[str, ...] = ()

    def to_error_details(self) -> dict[str, Any]:
        return {
            "reasons": [
                {
                    "code": r.code,
                    "message": r.message,
                    "capability": r.capability,
                }
                for r in self.reasons
            ],
            "missing_permissions": list(self.missing_permissions),
            "unsupported_capabilities": list(self.unsupported_capabilities),
        }


class PlatformPolicyEvaluator(ABC):
    """
    Platform-specific capability & eligibility evaluator interface.

    Each platform plugin (Instagram, WhatsApp, Telegram) registers one
    implementation at startup so the shared automation engine stays 100%
    platform-agnostic.
    """

    platform: str

    @abstractmethod
    def list_capabilities(self) -> dict[str, CapabilityRequirement]:
        """Return every known capability (including unsupported/restricted ones)."""

    @abstractmethod
    def evaluate_account_for_capabilities(
        self,
        account: AccountCapabilityContext,
        *,
        required_capabilities: tuple[str, ...],
        now: datetime | None = None,
    ) -> EligibilityCheckResult:
        """
        Check whether `account` currently satisfies all `required_capabilities`
        (account status, token expiry, granted permissions, webhook state,
        and platform support level). Used on template discovery, create, update,
        and activate!
        """

    @abstractmethod
    def evaluate_action_eligibility(
        self,
        account: AccountCapabilityContext,
        *,
        action_type: str,
        event_context: Mapping[str, Any],
        now: datetime | None = None,
    ) -> EligibilityCheckResult:
        """
        Runtime pre-flight eligibility check right before executing an external
        action (e.g., Instagram's 7-day Private Reply window or WhatsApp's 24h CSW).
        Used by Phase 4/5 execution engine.
        """


class PlatformPolicyRegistry:
    """Central registry mapping platform name -> PlatformPolicyEvaluator."""

    def __init__(self) -> None:
        self._evaluators: dict[str, PlatformPolicyEvaluator] = {}

    def register(self, evaluator: PlatformPolicyEvaluator) -> None:
        key = evaluator.platform.strip().lower()
        # Idempotent registration of the same class makes test/worker reloads safe.
        existing = self._evaluators.get(key)
        if existing is not None and type(existing) is not type(evaluator):
            raise ValueError(
                f"Conflicting policy evaluator already registered for platform '{key}'"
            )
        self._evaluators[key] = evaluator

    def get(self, platform: str) -> PlatformPolicyEvaluator:
        key = platform.strip().lower()
        evaluator = self._evaluators.get(key)
        if evaluator is None:
            raise BadRequestException(
                f"Platform '{platform}' does not have an automation policy evaluator registered"
            )
        return evaluator

    def list_platforms(self) -> list[str]:
        return sorted(self._evaluators.keys())


platform_policy_registry = PlatformPolicyRegistry()
