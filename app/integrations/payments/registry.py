"""Registry for resolving payment provider implementations by name."""

from __future__ import annotations

from app.core.config import settings
from app.core.enum.billing import PaymentProviderType
from app.core.exceptions import BadRequestException
from app.integrations.payments.base import PaymentProvider
from app.integrations.payments.manual_provider import ManualPaymentProvider
from app.integrations.payments.mock_provider import MockPaymentProvider

_PROVIDERS: dict[PaymentProviderType, PaymentProvider] = {
    PaymentProviderType.MOCK: MockPaymentProvider(),
    PaymentProviderType.MANUAL: ManualPaymentProvider(),
}


def get_payment_provider(
    provider: str | PaymentProviderType | None = None,
) -> PaymentProvider:
    raw_name = settings.payment_provider if provider is None else str(provider)
    try:
        provider_type = PaymentProviderType(raw_name.strip().lower())
    except ValueError as exc:
        raise BadRequestException(f"Unknown payment provider: {raw_name}") from exc

    instance = _PROVIDERS.get(provider_type)
    if instance is None:
        raise BadRequestException(
            f"Payment provider '{provider_type.value}' is not enabled in this MVP"
        )
    return instance
