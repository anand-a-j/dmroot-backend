"""Integration tests for full subscription lifecycle, top-ups, webhooks, out-of-order events, and scheduled jobs."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import asyncpg
import pytest

from app.core.config import settings
from app.core.enum.billing import (
    Currency,
    OverrideType,
    SubscriptionStatus,
    TopupPurchaseStatus,
)
from app.core.exceptions import (
    BadRequestException,
    InvalidStateTransitionException,
    WebhookSignatureException,
)
from app.modules.billing.schemas import (
    AdminBillingAssignRequest,
    AdminOverrideSpec,
    CheckoutRequest,
    DowngradeRequest,
)
from app.modules.billing.service import billing_service
from app.modules.entitlements.service import entitlement_service


def _sign_payload(body: dict) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(body).encode("utf-8")
    assert settings.billing_webhook_secret is not None
    sig = hmac.new(
        settings.billing_webhook_secret.get_secret_value().encode("utf-8"),
        raw,
        hashlib.sha256,
    ).hexdigest()
    return raw, {"X-Billing-Signature": f"sha256={sig}"}


async def test_trial_lifecycle_expiration_and_new_subscription_after_expiry(
    db_pool: asyncpg.Pool,
    org_factory,
    seed_catalog,
) -> None:
    org_id = await org_factory("Trial Lifecycle Org")
    trial_price_id = seed_catalog["prices"][("free_trial", "INR", "monthly")]["id"]
    starter_price_id = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]

    t0 = datetime.now(UTC) - timedelta(days=20)
    res = await billing_service.checkout(
        org_id,
        CheckoutRequest(
            checkout_type="subscription",
            plan_price_id=trial_price_id,
            idempotency_key="start-trial-1",
            start_trial=True,
        ),
        now=t0,
    )
    assert res.subscription_status is SubscriptionStatus.TRIALING

    # During trial -> 250 DMs allowed
    ent_during = await entitlement_service.resolve_entitlement(
        org_id, "ig.dm_sent", now=t0 + timedelta(days=5)
    )
    assert ent_during.is_allowed is True
    assert ent_during.limit == 250

    # After 14-day trial expires -> hourly job marks expired & denies entitlements
    exp_counts = await billing_service.process_expirations(now=datetime.now(UTC))
    assert exp_counts["expired"] >= 1

    ent_after = await entitlement_service.resolve_entitlement(org_id, "ig.dm_sent")
    assert ent_after.is_allowed is False

    # Starting a new paid subscription after expiration creates a new row & preserves history
    paid = await billing_service.checkout(
        org_id,
        CheckoutRequest(
            checkout_type="subscription",
            plan_price_id=starter_price_id,
            idempotency_key="paid-after-trial-1",
        ),
    )
    assert paid.subscription_status is SubscriptionStatus.ACTIVE
    total_rows = await db_pool.fetchval(
        "SELECT COUNT(*) FROM org_subscriptions WHERE org_id = $1", org_id
    )
    assert total_rows == 2


async def test_upgrade_downgrade_interval_change_and_cancel_precedence(
    db_pool: asyncpg.Pool,
    org_factory,
    seed_catalog,
) -> None:
    org_id = await org_factory("Upgrade Downgrade Org")
    starter_m = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]
    pro_m = seed_catalog["prices"][("pro", "INR", "monthly")]["id"]
    pro_y = seed_catalog["prices"][("pro", "INR", "yearly")]["id"]

    # 1. Start Starter monthly
    t0 = datetime.now(UTC)
    s1 = await billing_service.checkout(
        org_id,
        CheckoutRequest(
            checkout_type="subscription",
            plan_price_id=starter_m,
            idempotency_key="sub-starter-1",
        ),
        now=t0,
    )
    sub_before = await db_pool.fetchrow(
        "SELECT * FROM org_subscriptions WHERE id = $1", s1.subscription_id
    )

    # 2. Immediate upgrade to Pro monthly: keeps current_period_end, updates limit immediately
    up = await billing_service.checkout(
        org_id,
        CheckoutRequest(
            checkout_type="subscription",
            plan_price_id=pro_m,
            idempotency_key="upgrade-pro-1",
        ),
        now=t0 + timedelta(days=5),
    )
    assert up.status == "activated"
    sub_upgraded = await db_pool.fetchrow(
        "SELECT * FROM org_subscriptions WHERE id = $1", up.subscription_id
    )
    assert sub_upgraded["current_period_end"] == sub_before["current_period_end"]

    ent = await entitlement_service.get_entitlement(org_id, "ig.dm_sent")
    assert ent.limit == 15000

    # 3. Billing interval change (monthly -> yearly) schedules for next renewal
    iv = await billing_service.checkout(
        org_id,
        CheckoutRequest(
            checkout_type="subscription",
            plan_price_id=pro_y,
            idempotency_key="change-yearly-1",
        ),
        now=t0 + timedelta(days=6),
    )
    assert iv.scheduled_for_next_renewal is True

    # 4. Schedule downgrade back to Starter monthly
    dg = await billing_service.schedule_downgrade(
        org_id, DowngradeRequest(target_plan_price_id=starter_m)
    )
    assert dg.pending_plan_code == "starter"

    # 5. Request cancellation -> clears pending downgrade (cancellation takes precedence!)
    c1 = await billing_service.schedule_cancellation(org_id, now=t0 + timedelta(days=7))
    assert c1.cancel_at_period_end is True
    assert c1.status is SubscriptionStatus.ACTIVE  # still active until period end

    # Duplicate cancel is idempotent and preserves original canceled_at
    c2 = await billing_service.schedule_cancellation(org_id, now=t0 + timedelta(days=8))
    assert c2.canceled_at == c1.canceled_at

    # Cannot schedule downgrade while cancellation is pending
    with pytest.raises(InvalidStateTransitionException):
        await billing_service.schedule_downgrade(
            org_id, DowngradeRequest(target_plan_price_id=starter_m)
        )

    # Access remains intact before period end, then hourly expiration transitions to canceled
    assert (await entitlement_service.get_entitlement(org_id, "ig.dm_sent")).is_allowed is True
    await billing_service.process_expirations(now=sub_before["current_period_end"] + timedelta(minutes=1))
    sub_final = await db_pool.fetchrow(
        "SELECT status, pending_plan_id FROM org_subscriptions WHERE id = $1",
        s1.subscription_id,
    )
    assert sub_final["status"] == "canceled"
    assert sub_final["pending_plan_id"] is None


async def test_scheduled_downgrade_applied_at_renewal_job(
    db_pool: asyncpg.Pool,
    org_factory,
    seed_catalog,
) -> None:
    org_id = await org_factory("Scheduled Downgrade Org")
    pro_m = seed_catalog["prices"][("pro", "INR", "monthly")]["id"]
    starter_m = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]

    t0 = datetime.now(UTC) - timedelta(days=35)
    sub = await billing_service.checkout(
        org_id,
        CheckoutRequest(
            checkout_type="subscription",
            plan_price_id=pro_m,
            idempotency_key="pro-start-1",
        ),
        now=t0,
    )
    await billing_service.schedule_downgrade(
        org_id,
        DowngradeRequest(target_plan_price_id=starter_m),
        now=t0 + timedelta(days=10),
    )

    # Run hourly scheduled plan change job after period end
    applied = await billing_service.apply_pending_plan_changes(now=datetime.now(UTC))
    assert applied["applied"] >= 1

    updated = await db_pool.fetchrow(
        "SELECT status, plan_id, pending_plan_id, current_period_end FROM org_subscriptions WHERE id = $1",
        sub.subscription_id,
    )
    assert updated["status"] == "active"
    assert updated["plan_id"] == seed_catalog["plans"]["starter"]
    assert updated["pending_plan_id"] is None
    assert updated["current_period_end"] > datetime.now(UTC)


async def test_past_due_grace_recovery_webhooks_out_of_order_and_retry(
    db_pool: asyncpg.Pool,
    org_factory,
    seed_catalog,
) -> None:
    org_id = await org_factory("Webhook Lifecycle Org")
    starter_m = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]

    t0 = datetime.now(UTC) - timedelta(days=30)
    res = await billing_service.checkout(
        org_id,
        CheckoutRequest(
            checkout_type="subscription",
            plan_price_id=starter_m,
            idempotency_key="wh-sub-1",
        ),
        now=t0,
    )
    sub_row = await db_pool.fetchrow(
        "SELECT provider_subscription_id, current_period_end FROM org_subscriptions WHERE id = $1",
        res.subscription_id,
    )
    prov_sub_id = sub_row["provider_subscription_id"]
    p_end = sub_row["current_period_end"]

    # 1. Invalid webhook signature rejected
    with pytest.raises(WebhookSignatureException):
        await billing_service.process_webhook(
            provider_name="mock",
            raw_body=b'{"event_id":"bad","event_type":"subscription.past_due","data":{}}',
            headers={"X-Billing-Signature": "sha256=invalid"},
        )

    # 2. Renewal failed -> past_due (grace retains entitlements for 3 days)
    t_past_due = p_end + timedelta(hours=1)
    evt_pd_id = f"evt_pd_{uuid4().hex[:8]}"
    raw, headers = _sign_payload(
        {
            "event_id": evt_pd_id,
            "event_type": "subscription.past_due",
            "created_at": t_past_due.isoformat(),
            "data": {"provider_subscription_id": prov_sub_id},
        }
    )
    r_pd = await billing_service.process_webhook(
        provider_name="mock", raw_body=raw, headers=headers, now=t_past_due
    )
    assert r_pd.status == "processed"
    assert r_pd.duplicate is False

    # Duplicate webhook delivery is cleanly deduplicated
    r_pd_dup = await billing_service.process_webhook(
        provider_name="mock", raw_body=raw, headers=headers, now=t_past_due
    )
    assert r_pd_dup.duplicate is True

    # Within grace -> allowed; after grace -> denied
    assert (
        await entitlement_service.resolve_entitlement(
            org_id, "ig.dm_sent", now=p_end + timedelta(days=2)
        )
    ).is_allowed is True
    assert (
        await entitlement_service.resolve_entitlement(
            org_id, "ig.dm_sent", now=p_end + timedelta(days=4)
        )
    ).is_allowed is False

    # 3. Payment recovered via subscription.renewed webhook
    t_renew = p_end + timedelta(days=1)
    evt_ren_id = f"evt_ren_{uuid4().hex[:8]}"
    raw_ren, headers_ren = _sign_payload(
        {
            "event_id": evt_ren_id,
            "event_type": "subscription.renewed",
            "created_at": t_renew.isoformat(),
            "data": {
                "provider_subscription_id": prov_sub_id,
                "period_start": t_renew.isoformat(),
                "period_end": (t_renew + timedelta(days=30)).isoformat(),
            },
        }
    )
    await billing_service.process_webhook(
        provider_name="mock", raw_body=raw_ren, headers=headers_ren, now=t_renew
    )
    recovered = await db_pool.fetchrow(
        "SELECT status FROM org_subscriptions WHERE id = $1", res.subscription_id
    )
    assert recovered["status"] == "active"

    # 4. Out-of-order older past_due event MUST NOT overwrite newer renewal!
    evt_stale_id = f"evt_stale_{uuid4().hex[:8]}"
    raw_stale, headers_stale = _sign_payload(
        {
            "event_id": evt_stale_id,
            "event_type": "subscription.past_due",
            "created_at": (t_renew - timedelta(hours=2)).isoformat(),
            "data": {"provider_subscription_id": prov_sub_id},
        }
    )
    r_stale = await billing_service.process_webhook(
        provider_name="mock", raw_body=raw_stale, headers=headers_stale, now=t_renew
    )
    assert r_stale.ignored_out_of_order is True
    still_active = await db_pool.fetchval(
        "SELECT status FROM org_subscriptions WHERE id = $1", res.subscription_id
    )
    assert still_active == "active"

    # 5. Simulated transaction failure -> marked failed (not processed) -> retry job recovers
    evt_retry_id = f"evt_retry_{uuid4().hex[:8]}"
    raw_retry, headers_retry = _sign_payload(
        {
            "event_id": evt_retry_id,
            "event_type": "subscription.canceled",
            "created_at": (t_renew + timedelta(hours=5)).isoformat(),
            "data": {"provider_subscription_id": prov_sub_id},
        }
    )
    with patch.object(
        billing_service,
        "_apply_normalized_event_in_tx",
        new=AsyncMock(side_effect=RuntimeError("transient db error")),
    ):
        with pytest.raises(RuntimeError):
            await billing_service.process_webhook(
                provider_name="mock",
                raw_body=raw_retry,
                headers=headers_retry,
                now=t_renew + timedelta(hours=5),
            )

    failed_row = await db_pool.fetchrow(
        "SELECT status, attempt_count, failure_reason FROM billing_webhook_events WHERE provider_event_id = $1",
        evt_retry_id,
    )
    assert failed_row["status"] == "failed"
    assert failed_row["attempt_count"] == 1
    assert failed_row["failure_reason"] == "RuntimeError"

    # Retry recovery succeeds
    retry_summary = await billing_service.retry_failed_webhooks(
        now=t_renew + timedelta(hours=6)
    )
    assert retry_summary["processed"] >= 1
    assert (
        await db_pool.fetchval(
            "SELECT status FROM org_subscriptions WHERE id = $1", res.subscription_id
        )
        == "canceled"
    )

    # Cleanup webhook rows created by this test
    await db_pool.execute(
        "DELETE FROM billing_webhook_events WHERE provider_event_id = ANY($1::text[])",
        [evt_pd_id, evt_ren_id, evt_stale_id, evt_retry_id],
    )


async def test_topup_purchase_dedupe_refund_and_manual_admin_assignment(
    db_pool: asyncpg.Pool,
    org_factory,
    user_factory,
    seed_catalog,
) -> None:
    org_id = await org_factory("Topup & Manual Org")
    admin_user = await user_factory(org_id=None, role="platform_admin")
    starter_m = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]
    topup_1k = seed_catalog["topups"]["mock_topup_ig_dm_1k_inr"]["id"]

    await billing_service.checkout(
        org_id,
        CheckoutRequest(
            checkout_type="subscription",
            plan_price_id=starter_m,
            idempotency_key="topup-base-sub",
        ),
    )

    # Buy 1,000 DM top-up (idempotent)
    tp1 = await billing_service.checkout(
        org_id,
        CheckoutRequest(
            checkout_type="topup",
            topup_product_id=topup_1k,
            idempotency_key="topup-buy-1",
        ),
    )
    tp1_dup = await billing_service.checkout(
        org_id,
        CheckoutRequest(
            checkout_type="topup",
            topup_product_id=topup_1k,
            idempotency_key="topup-buy-1",
        ),
    )
    assert tp1.topup_purchase_id == tp1_dup.topup_purchase_id
    assert tp1.topup_status is TopupPurchaseStatus.PAID

    # Duplicate complete_topup_purchase call must NOT create duplicate grant
    await billing_service.complete_topup_purchase(purchase_id=tp1.topup_purchase_id)
    grant_count = await db_pool.fetchval(
        "SELECT COUNT(*) FROM org_entitlement_overrides WHERE org_id = $1 AND source_type = 'topup'",
        org_id,
    )
    assert grant_count == 1
    assert (await entitlement_service.get_entitlement(org_id, "ig.dm_sent")).limit == 3000

    # Consume 2,500 DMs, then refund top-up -> limit drops to 2000, remaining clamps cleanly to 0 (never negative)
    await entitlement_service.record_usage(org_id, "ig.dm_sent", 2500, "bulk-dm-1")
    await billing_service.refund_topup_purchase(purchase_id=tp1.topup_purchase_id)
    ent_after_refund = await entitlement_service.get_entitlement(org_id, "ig.dm_sent")
    assert ent_after_refund.limit == 2000
    assert ent_after_refund.used_amount == 2500
    assert ent_after_refund.remaining_amount == 0

    # Manual superadmin assignment: assign custom period + permanent override + revoke
    now = datetime.now(UTC)
    assign_res = await billing_service.admin_assign(
        actor_user_id=admin_user["id"],
        payload=AdminBillingAssignRequest(
            org_id=org_id,
            action="assign_plan",
            plan_code="business",
            currency=Currency.USD,
            amount=9900,
            period_start=now,
            period_end=now + timedelta(days=90),
            reason="Enterprise custom deal",
        ),
    )
    assert assign_res.subscription_id is not None

    ov_res = await billing_service.admin_assign(
        actor_user_id=admin_user["id"],
        payload=AdminBillingAssignRequest(
            org_id=org_id,
            action="create_override",
            override=AdminOverrideSpec(
                feature_code="wa.enabled",
                override_type=OverrideType.SET,
                value=1,
                priority=50,
                reason="Early WhatsApp beta access",
            ),
        ),
    )
    assert ov_res.override_id is not None
    assert (await entitlement_service.get_entitlement(org_id, "wa.enabled")).is_allowed is True

    # Revoke overrides -> wa.enabled returns to disabled
    revoke_res = await billing_service.admin_assign(
        actor_user_id=admin_user["id"],
        payload=AdminBillingAssignRequest(
            org_id=org_id,
            action="revoke_overrides",
            feature_code="wa.enabled",
        ),
    )
    assert revoke_res.revoked_count == 1
    assert (await entitlement_service.get_entitlement(org_id, "wa.enabled")).is_allowed is False


async def test_inactive_plan_price_rejected(
    db_pool: asyncpg.Pool,
    org_factory,
    seed_catalog,
) -> None:
    org_id = await org_factory("Inactive Price Org")
    starter_id = seed_catalog["plans"]["starter"]
    inactive_price_id = uuid4()
    await db_pool.execute(
        """
        INSERT INTO plan_prices (id, plan_id, currency, amount, billing_interval, provider, is_active)
        VALUES ($1, $2, 'INR', 50000, 'monthly', 'mock', FALSE)
        """,
        inactive_price_id,
        starter_id,
    )
    try:
        with pytest.raises(BadRequestException):
            await billing_service.checkout(
                org_id,
                CheckoutRequest(
                    checkout_type="subscription",
                    plan_price_id=inactive_price_id,
                    idempotency_key="inactive-price-try",
                ),
            )
    finally:
        await db_pool.execute(
            "DELETE FROM plan_prices WHERE id = $1", inactive_price_id
        )


async def test_trial_conversion_past_due_expiration_manual_expiration_and_topup_expiry(
    db_pool: asyncpg.Pool,
    org_factory,
    user_factory,
    seed_catalog,
) -> None:
    from app.core.exceptions import NotFoundException
    from app.workers.celery_app import celery_app

    celery_app.loader.import_default_modules()

    # Verify all 5 billing Beat tasks are registered on Celery app
    for task_name in (
        "billing.apply_scheduled_plan_changes",
        "billing.expire_subscriptions",
        "billing.expire_topups",
        "billing.reconcile_usage",
        "billing.retry_failed_webhooks",
    ):
        assert task_name in celery_app.tasks

    org_id = await org_factory("Conversion & Expiry Org")
    superadmin = await user_factory(org_id=None, role="platform_admin")
    trial_price = seed_catalog["prices"][("free_trial", "INR", "monthly")]["id"]
    business_price = seed_catalog["prices"][("business", "INR", "monthly")]["id"]
    topup_1k = seed_catalog["topups"]["mock_topup_ig_dm_1k_inr"]["id"]

    # Nonexistent price rejected with NotFoundException
    with pytest.raises(NotFoundException):
        await billing_service.checkout(
            org_id,
            CheckoutRequest(
                checkout_type="subscription",
                plan_price_id=uuid4(),
                idempotency_key="missing-price-1",
            ),
        )

    # 1. Start trial -> convert trial to Business (unlimited ig.automations_active!)
    t0 = datetime.now(UTC)
    t_sub = await billing_service.checkout(
        org_id,
        CheckoutRequest(
            checkout_type="subscription",
            plan_price_id=trial_price,
            idempotency_key="conv-trial-1",
            start_trial=True,
        ),
        now=t0,
    )
    assert t_sub.subscription_status is SubscriptionStatus.TRIALING

    conv = await billing_service.checkout(
        org_id,
        CheckoutRequest(
            checkout_type="subscription",
            plan_price_id=business_price,
            idempotency_key="conv-biz-1",
        ),
        now=t0 + timedelta(days=2),
    )
    assert conv.subscription_status is SubscriptionStatus.ACTIVE
    assert conv.subscription_id == t_sub.subscription_id

    auto_ent = await entitlement_service.get_entitlement(org_id, "ig.automations_active")
    assert auto_ent.is_allowed is True
    assert auto_ent.is_unlimited is True
    assert auto_ent.limit is None

    # 2. Top-up expiration removes extra quota and invalidates cache via process_expired_overrides()
    tp = await billing_service.checkout(
        org_id,
        CheckoutRequest(
            checkout_type="topup",
            topup_product_id=topup_1k,
            idempotency_key="exp-topup-1",
        ),
        now=t0 + timedelta(days=2),
    )
    assert (await entitlement_service.get_entitlement(org_id, "ig.dm_sent")).limit == 76000

    # Force top-up override to expire 1 minute ago and run Beat task service
    await db_pool.execute(
        """
        UPDATE org_entitlement_overrides
        SET expires_at = NOW() - INTERVAL '1 minute'
        WHERE org_id = $1 AND source_type = 'topup' AND source_reference_id = $2
        """,
        org_id,
        str(tp.topup_purchase_id),
    )
    invalidated = await entitlement_service.process_expired_overrides()
    assert invalidated >= 1
    assert (await entitlement_service.get_entitlement(org_id, "ig.dm_sent")).limit == 75000

    # 3. Past-due grace expiration -> hourly job transitions past_due -> expired
    await db_pool.execute(
        """
        UPDATE org_subscriptions
        SET status = 'past_due',
            current_period_start = NOW() - INTERVAL '35 days',
            current_period_end = NOW() - INTERVAL '5 days'
        WHERE id = $1
        """,
        conv.subscription_id,
    )
    res_pd_exp = await billing_service.process_expirations()
    assert res_pd_exp["expired"] >= 1
    assert (
        await db_pool.fetchval(
            "SELECT status FROM org_subscriptions WHERE id = $1", conv.subscription_id
        )
        == "expired"
    )

    # 4. Manual subscription expiration
    manual = await billing_service.admin_assign(
        actor_user_id=superadmin["id"],
        payload=AdminBillingAssignRequest(
            org_id=org_id,
            action="assign_plan",
            plan_code="starter",
            period_start=datetime.now(UTC) - timedelta(days=31),
            period_end=datetime.now(UTC) - timedelta(days=1),
            reason="Short manual trial",
        ),
    )
    res_man_exp = await billing_service.process_expirations()
    assert res_man_exp["expired"] >= 1
    assert (
        await db_pool.fetchval(
            "SELECT status FROM org_subscriptions WHERE id = $1", manual.subscription_id
        )
        == "expired"
    )
