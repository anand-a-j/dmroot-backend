"""ManualPaymentProvider for superadmin-assigned custom/enterprise subscriptions."""

from __future__ import annotations

from collections.abc import Mapping
from uuid import UUID

from app.core.enum.billing import PaymentProviderType
from app.core.exceptions import BadRequestException
from app.integrations.payments.base import (
    CheckoutRequestContext,
    NormalizedBillingEvent,
    PaymentProvider,
    ProviderCancelResult,
    ProviderCheckoutResult,
)


class ManualPaymentProvider(PaymentProvider):
    provider_type = PaymentProviderType.MANUAL

    async def create_checkout(
        self,
        context: CheckoutRequestContext,
    ) -> ProviderCheckoutResult:
        raise BadRequestException(
            "Manual subscriptions can only be assigned by platform administrators"
        )

    async def cancel_subscription(
        self,
        *,
        provider_subscription_id: str | None,
        org_id: UUID,
    ) -> ProviderCancelResult:
        return ProviderCancelResult(
            provider=self.provider_type,
            cancel_at_period_end=True,
            bypassed=True,
        )

    def verify_webhook_signature(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
    ) -> bool:
        return False

    def parse_webhook_event(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
    ) -> NormalizedBillingEvent:
        raise BadRequestException("Manual provider does not accept external webhooks")
