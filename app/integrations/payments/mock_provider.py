"""
MockPaymentProvider for development, testing, and MVP launch without a live gateway.

Controlled by PAYMENT_PROVIDER=mock.
Returns normalized results so BillingService runs the exact same transactional
state machine and entitlement invalidation paths as future live gateways.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.core.config import settings
from app.core.enum.billing import BillingEventType, Currency, PaymentProviderType
from app.core.exceptions import BadRequestException
from app.integrations.payments.base import (
    CheckoutRequestContext,
    NormalizedBillingEvent,
    PaymentProvider,
    ProviderCancelResult,
    ProviderCheckoutResult,
)

_SIGNATURE_HEADER = "x-billing-signature"
_SENSITIVE_KEYS = frozenset(
    {
        "card",
        "card_number",
        "cvv",
        "cvc",
        "secret",
        "token",
        "authorization",
        "bank_account",
        "customer_email",
        "customer_phone",
    }
)


def _sanitize_payload(data: Any) -> Any:
    if isinstance(data, dict):
        return {
            k: _sanitize_payload(v)
            for k, v in data.items()
            if k.lower() not in _SENSITIVE_KEYS
        }
    if isinstance(data, list):
        return [_sanitize_payload(item) for item in data]
    return data


def _parse_optional_uuid(value: Any, field_name: str) -> UUID | None:
    if value is None or value == "":
        return None
    try:
        return UUID(str(value))
    except ValueError as exc:
        raise BadRequestException(f"Invalid UUID in webhook field '{field_name}'") from exc


def _parse_optional_datetime(value: Any, field_name: str) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
        except ValueError as exc:
            raise BadRequestException(
                f"Invalid timestamp in webhook field '{field_name}'"
            ) from exc
    raise BadRequestException(f"Invalid timestamp in webhook field '{field_name}'")


class MockPaymentProvider(PaymentProvider):
    provider_type = PaymentProviderType.MOCK

    async def create_checkout(
        self,
        context: CheckoutRequestContext,
    ) -> ProviderCheckoutResult:
        digest = hashlib.sha256(
            f"{context.org_id}:{context.checkout_type}:{context.idempotency_key}".encode("utf-8")
        ).hexdigest()[:20]

        if context.checkout_type == "subscription":
            return ProviderCheckoutResult(
                status="activated",
                bypassed=True,
                provider=self.provider_type,
                provider_subscription_id=f"mock_sub_{digest}",
            )

        return ProviderCheckoutResult(
            status="activated",
            bypassed=True,
            provider=self.provider_type,
            provider_payment_id=f"mock_pay_{digest}",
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
        secret = settings.billing_webhook_secret
        if secret is None or not secret.get_secret_value().strip():
            return False

        header_value = None
        for key, value in headers.items():
            if key.lower() == _SIGNATURE_HEADER:
                header_value = value.strip()
                break

        if not header_value:
            return False

        provided_digest = (
            header_value[7:] if header_value.startswith("sha256=") else header_value
        )
        expected_digest = hmac.new(
            secret.get_secret_value().encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(provided_digest, expected_digest)

    def parse_webhook_event(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
    ) -> NormalizedBillingEvent:
        try:
            body = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise BadRequestException("Malformed webhook JSON payload") from exc

        if not isinstance(body, dict):
            raise BadRequestException("Webhook payload must be a JSON object")

        event_id = str(body.get("event_id") or "").strip()
        if not event_id:
            raise BadRequestException("Webhook payload missing 'event_id'")

        raw_type = str(body.get("event_type") or "").strip()
        try:
            event_type = BillingEventType(raw_type)
        except ValueError as exc:
            raise BadRequestException(f"Unsupported billing event type: {raw_type}") from exc

        data = body.get("data") or {}
        if not isinstance(data, dict):
            raise BadRequestException("Webhook 'data' must be a JSON object")

        currency: Currency | None = None
        if data.get("currency") is not None:
            try:
                currency = Currency(str(data["currency"]).upper())
            except ValueError as exc:
                raise BadRequestException("Unsupported currency in webhook payload") from exc

        amount: int | None = None
        if data.get("amount") is not None:
            try:
                amount = int(data["amount"])
            except (TypeError, ValueError) as exc:
                raise BadRequestException("Invalid amount in webhook payload") from exc
            if amount < 0:
                raise BadRequestException("Webhook amount cannot be negative")

        sanitized = _sanitize_payload(
            {
                "event_id": event_id,
                "event_type": event_type.value,
                "created_at": body.get("created_at"),
                "data": data,
            }
        )

        return NormalizedBillingEvent(
            provider=self.provider_type,
            provider_event_id=event_id,
            event_type=event_type,
            provider_event_created_at=_parse_optional_datetime(
                body.get("created_at"), "created_at"
            ),
            org_id=_parse_optional_uuid(data.get("org_id"), "data.org_id"),
            provider_subscription_id=(
                str(data["provider_subscription_id"]).strip()
                if data.get("provider_subscription_id")
                else None
            ),
            provider_payment_id=(
                str(data["provider_payment_id"]).strip()
                if data.get("provider_payment_id")
                else None
            ),
            topup_purchase_id=_parse_optional_uuid(
                data.get("topup_purchase_id"), "data.topup_purchase_id"
            ),
            plan_id=_parse_optional_uuid(data.get("plan_id"), "data.plan_id"),
            plan_price_id=_parse_optional_uuid(
                data.get("plan_price_id"), "data.plan_price_id"
            ),
            currency=currency,
            amount=amount,
            period_start=_parse_optional_datetime(
                data.get("period_start"), "data.period_start"
            ),
            period_end=_parse_optional_datetime(
                data.get("period_end"), "data.period_end"
            ),
            sanitized_payload=sanitized,
        )
