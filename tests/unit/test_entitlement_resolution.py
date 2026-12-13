"""Unit tests for entitlement resolution math, override precedence, providers, and period helpers."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.core.config import settings
from app.core.enum.billing import BillingEventType, BillingInterval, Currency
from app.core.exceptions import BadRequestException
from app.integrations.payments.base import CheckoutRequestContext
from app.integrations.payments.manual_provider import ManualPaymentProvider
from app.integrations.payments.mock_provider import MockPaymentProvider
from app.modules.billing.service import advance_billing_period
from app.modules.entitlements.service import (
    compute_effective_limit,
    evaluate_subscription_eligibility,
)


def test_subscription_eligibility_rules() -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)

    # Missing subscription -> denied
    assert evaluate_subscription_eligibility(None, now=now) == (False, False, None)

    # Active within period -> eligible
    sub_active = {"status": "active", "current_period_end": now + timedelta(days=5)}
    eligible, in_grace, until = evaluate_subscription_eligibility(sub_active, now=now)
    assert eligible is True
    assert in_grace is False
    assert until == now + timedelta(days=5)

    # Active expired period -> denied
    sub_active_expired = {
        "status": "active",
        "current_period_end": now - timedelta(seconds=1),
    }
    assert evaluate_subscription_eligibility(sub_active_expired, now=now)[0] is False

    # Trialing within period -> eligible; past period -> denied
    sub_trial = {"status": "trialing", "current_period_end": now + timedelta(days=2)}
    assert evaluate_subscription_eligibility(sub_trial, now=now)[0] is True
    sub_trial_expired = {
        "status": "trialing",
        "current_period_end": now - timedelta(minutes=1),
    }
    assert evaluate_subscription_eligibility(sub_trial_expired, now=now)[0] is False

    # Past-due inside 3-day grace -> eligible (in grace)
    sub_grace = {"status": "past_due", "current_period_end": now - timedelta(days=2)}
    eligible, in_grace, until = evaluate_subscription_eligibility(
        sub_grace, now=now, grace_period_days=3
    )
    assert eligible is True
    assert in_grace is True
    assert until == now + timedelta(days=1)

    # Past-due outside 3-day grace -> denied
    sub_past_grace = {
        "status": "past_due",
        "current_period_end": now - timedelta(days=4),
    }
    assert (
        evaluate_subscription_eligibility(
            sub_past_grace, now=now, grace_period_days=3
        )[0]
        is False
    )

    # Canceled & expired -> denied even if period_end is in the future
    for terminal in ("canceled", "expired"):
        sub_term = {"status": terminal, "current_period_end": now + timedelta(days=10)}
        assert evaluate_subscription_eligibility(sub_term, now=now)[0] is False


def test_compute_effective_limit_base_and_overrides() -> None:
    # Missing base entitlement -> denied (NOT unlimited)
    assert compute_effective_limit(
        base_exists=False, base_limit=None, active_overrides=[]
    ) == (False, 0, False)

    # NULL base -> unlimited
    assert compute_effective_limit(
        base_exists=True, base_limit=None, active_overrides=[]
    ) == (True, None, True)

    # 0 base -> disabled
    assert compute_effective_limit(
        base_exists=True, base_limit=0, active_overrides=[]
    ) == (False, 0, False)

    # Finite base + multiple ADD overrides
    assert compute_effective_limit(
        base_exists=True,
        base_limit=2000,
        active_overrides=[
            {"override_type": "add", "value": 1000},
            {"override_type": "add", "value": 5000},
        ],
    ) == (True, 8000, False)

    # Unlimited base + ADD override -> remains unlimited
    assert compute_effective_limit(
        base_exists=True,
        base_limit=None,
        active_overrides=[{"override_type": "add", "value": 500}],
    ) == (True, None, True)

    # Disabled base (0) + positive ADD grant -> becomes allowed
    assert compute_effective_limit(
        base_exists=True,
        base_limit=0,
        active_overrides=[{"override_type": "add", "value": 100}],
    ) == (True, 100, False)

    # Multiple SET overrides (list pre-sorted by priority DESC, created_at DESC, id DESC)
    assert compute_effective_limit(
        base_exists=True,
        base_limit=2000,
        active_overrides=[
            {"override_type": "set", "value": 50000},  # highest precedence
            {"override_type": "set", "value": 10000},
            {"override_type": "add", "value": 2500},
        ],
    ) == (True, 52500, False)

    # SET override to NULL (unlimited) overrides finite base
    assert compute_effective_limit(
        base_exists=True,
        base_limit=2000,
        active_overrides=[
            {"override_type": "set", "value": None},
            {"override_type": "add", "value": 1000},
        ],
    ) == (True, None, True)

    # SET override to 0 disables a finite base
    assert compute_effective_limit(
        base_exists=True,
        base_limit=2000,
        active_overrides=[{"override_type": "set", "value": 0}],
    ) == (False, 0, False)


def test_advance_billing_period_edge_cases() -> None:
    jan_31 = datetime(2026, 1, 31, 10, 0, tzinfo=UTC)
    assert advance_billing_period(jan_31, BillingInterval.MONTHLY) == datetime(
        2026, 2, 28, 10, 0, tzinfo=UTC
    )

    leap_feb_29 = datetime(2028, 2, 29, 10, 0, tzinfo=UTC)
    assert advance_billing_period(leap_feb_29, BillingInterval.YEARLY) == datetime(
        2029, 2, 28, 10, 0, tzinfo=UTC
    )

    assert advance_billing_period(
        jan_31, BillingInterval.MONTHLY, trial_days=14
    ) == jan_31 + timedelta(days=14)


async def test_mock_and_manual_payment_providers() -> None:
    mock = MockPaymentProvider()
    org_id = uuid4()
    ctx = CheckoutRequestContext(
        org_id=org_id,
        checkout_type="subscription",
        amount=99900,
        currency=Currency.INR,
        idempotency_key="chk-123",
    )
    res1 = await mock.create_checkout(ctx)
    res2 = await mock.create_checkout(ctx)
    assert res1.status == "activated"
    assert res1.bypassed is True
    assert res1.provider_subscription_id == res2.provider_subscription_id

    # Webhook HMAC verification + sanitization
    raw = json.dumps(
        {
            "event_id": "evt_001",
            "event_type": "subscription.renewed",
            "created_at": "2026-06-15T12:00:00Z",
            "data": {
                "provider_subscription_id": "mock_sub_abc",
                "card_number": "4111111111111111",
                "secret": "do-not-store",
            },
        }
    ).encode("utf-8")

    assert settings.billing_webhook_secret is not None
    sig = hmac.new(
        settings.billing_webhook_secret.get_secret_value().encode("utf-8"),
        raw,
        hashlib.sha256,
    ).hexdigest()

    assert mock.verify_webhook_signature(raw, {"X-Billing-Signature": f"sha256={sig}"}) is True
    assert mock.verify_webhook_signature(raw, {"X-Billing-Signature": "sha256=bad"}) is False
    assert mock.verify_webhook_signature(raw, {}) is False

    event = mock.parse_webhook_event(raw, {})
    assert event.event_type is BillingEventType.SUBSCRIPTION_RENEWED
    assert event.provider_event_id == "evt_001"
    assert "card_number" not in event.sanitized_payload["data"]
    assert "secret" not in event.sanitized_payload["data"]

    # Manual provider rejects self-serve checkout & external webhooks
    manual = ManualPaymentProvider()
    with pytest.raises(BadRequestException):
        await manual.create_checkout(ctx)
    assert manual.verify_webhook_signature(raw, {}) is False
    with pytest.raises(BadRequestException):
        manual.parse_webhook_event(raw, {})
