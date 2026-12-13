"""
Normalized PaymentProvider interface.

All payment provider payloads and responses are normalized here before reaching
BillingService so gateway-specific details never leak into application modules.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from app.core.enum.billing import (
    BillingEventType,
    BillingInterval,
    Currency,
    PaymentProviderType,
)


@dataclass(frozen=True, slots=True)
class CheckoutRequestContext:
    org_id: UUID
    checkout_type: Literal["subscription", "topup"]
    amount: int
    currency: Currency
    idempotency_key: str
    plan_id: UUID | None = None
    plan_code: str | None = None
    plan_price_id: UUID | None = None
    billing_interval: BillingInterval | None = None
    provider_price_id: str | None = None
    topup_product_id: UUID | None = None
    topup_purchase_id: UUID | None = None
    provider_product_id: str | None = None
    start_trial: bool = False


@dataclass(frozen=True, slots=True)
class ProviderCheckoutResult:
    status: str  # "activated" | "pending"
    bypassed: bool
    provider: PaymentProviderType
    provider_subscription_id: str | None = None
    provider_payment_id: str | None = None
    checkout_url: str | None = None


@dataclass(frozen=True, slots=True)
class ProviderCancelResult:
    provider: PaymentProviderType
    cancel_at_period_end: bool = True
    bypassed: bool = False


@dataclass(frozen=True, slots=True)
class NormalizedBillingEvent:
    provider: PaymentProviderType
    provider_event_id: str
    event_type: BillingEventType
    provider_event_created_at: datetime | None = None
    org_id: UUID | None = None
    provider_subscription_id: str | None = None
    provider_payment_id: str | None = None
    topup_purchase_id: UUID | None = None
    plan_id: UUID | None = None
    plan_price_id: UUID | None = None
    currency: Currency | None = None
    amount: int | None = None
    period_start: datetime | None = None
    period_end: datetime | None = None
    sanitized_payload: dict[str, Any] = field(default_factory=dict)


class PaymentProvider(ABC):
    provider_type: PaymentProviderType

    @abstractmethod
    async def create_checkout(
        self,
        context: CheckoutRequestContext,
    ) -> ProviderCheckoutResult:
        """Start or complete a subscription or top-up checkout."""

    @abstractmethod
    async def cancel_subscription(
        self,
        *,
        provider_subscription_id: str | None,
        org_id: UUID,
    ) -> ProviderCancelResult:
        """Request period-end cancellation on the payment provider."""

    @abstractmethod
    def verify_webhook_signature(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
    ) -> bool:
        """Verify authenticity of an incoming raw webhook request."""

    @abstractmethod
    def parse_webhook_event(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
    ) -> NormalizedBillingEvent:
        """Normalize a verified webhook payload into an internal event."""
