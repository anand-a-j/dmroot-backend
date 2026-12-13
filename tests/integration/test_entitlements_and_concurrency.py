"""Integration tests for EntitlementService, Redis caching/fallback, atomic usage, concurrency, and DM dispatch."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import asyncpg
import pytest

from app.core.database import transaction
from app.core.enum.billing import UsageEventStatus
from app.core.exceptions import (
    InvalidStateTransitionException,
    QuotaExceededException,
)
from app.core.redis import get_redis
from app.core.security import encrypt_token
from app.integrations.instagram.client import SendResult
from app.integrations.instagram.oauth import ConnectionGrant
from app.integrations.meta.errors import (
    MetaTransportError,
    MetaWindowClosedError,
)
from app.integrations.meta.meta_constants import InstagramLoginSetup
from app.modules.billing.schemas import CheckoutRequest
from app.modules.billing.service import billing_service
from app.modules.connected_accounts.providers.instagram import bridge
from app.modules.entitlements import cache as entitlement_cache
from app.modules.entitlements.service import entitlement_service
from app.modules.webhooks.dm_dispatcher import (
    dispatch_instagram_dm,
    enforce_automation_activation_limit,
)


async def _activate_plan(org_id: UUID, price_id: UUID, key: str = "init-sub") -> None:
    await billing_service.checkout(
        org_id,
        CheckoutRequest(
            checkout_type="subscription",
            plan_price_id=price_id,
            idempotency_key=key,
        ),
    )


async def test_entitlement_resolution_overrides_cache_and_redis_fallback(
    db_pool: asyncpg.Pool,
    org_factory,
    seed_catalog,
) -> None:
    org_id = await org_factory("Entitlement Org")

    # Without subscription: every feature denied
    denied = await entitlement_service.get_entitlement(org_id, "ig.dm_sent")
    assert denied.is_allowed is False
    assert denied.limit == 0

    # Unknown feature denied
    unknown = await entitlement_service.get_entitlement(org_id, "does.not.exist")
    assert unknown.is_allowed is False

    # Activate Starter (ig.accounts=1, ig.dm_sent=2000, ig.remove_branding=0)
    starter_price_id = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]
    await _activate_plan(org_id, starter_price_id)

    dm_ent = await entitlement_service.get_entitlement(org_id, "ig.dm_sent")
    assert dm_ent.is_allowed is True
    assert dm_ent.limit == 2000
    assert dm_ent.remaining_amount == 2000

    branding = await entitlement_service.get_entitlement(org_id, "ig.remove_branding")
    assert branding.is_allowed is False

    # Confirm Redis cache populated at org:{org_id}:entitlements
    raw_cache = await get_redis().get(entitlement_cache.entitlement_cache_key(org_id))
    assert raw_cache is not None

    # Add competing SET overrides (priority 10 beats priority 5), ADD override, and expired override
    now = datetime.now(UTC)
    await db_pool.execute(
        """
        INSERT INTO org_entitlement_overrides (org_id, feature_code, override_type, value, priority, reason, source_type, expires_at)
        VALUES
            ($1, 'ig.dm_sent', 'set', 5000, 5, 'lower priority', 'admin', NULL),
            ($1, 'ig.dm_sent', 'set', 10000, 10, 'higher priority', 'admin', NULL),
            ($1, 'ig.dm_sent', 'add', 1500, 0, 'promo bonus', 'promotion', $2),
            ($1, 'ig.dm_sent', 'add', 99999, 0, 'expired bonus', 'promotion', $3)
        """,
        org_id,
        now + timedelta(days=5),
        now - timedelta(minutes=5),
    )
    await entitlement_cache.invalidate_org_entitlements(org_id)

    resolved = await entitlement_service.get_entitlement(org_id, "ig.dm_sent")
    assert resolved.limit == 11500  # 10000 (priority 10) + 1500 active add; expired ignored

    # Redis failure fallback: must fall back to PostgreSQL, NEVER grant unlimited access
    class BrokenRedis:
        async def get(self, *args, **kwargs):
            raise ConnectionError("Redis unavailable")

        async def set(self, *args, **kwargs):
            raise ConnectionError("Redis unavailable")

        async def delete(self, *args, **kwargs):
            raise ConnectionError("Redis unavailable")

    with patch("app.modules.entitlements.cache.get_redis", return_value=BrokenRedis()):
        fallback_ent = await entitlement_service.get_entitlement(org_id, "ig.dm_sent")
        assert fallback_ent.is_allowed is True
        assert fallback_ent.is_unlimited is False
        assert fallback_ent.limit == 11500


async def test_usage_reservation_idempotency_transitions_and_period_boundary(
    db_pool: asyncpg.Pool,
    org_factory,
    seed_catalog,
) -> None:
    org_id = await org_factory("Reservation Org")
    starter_price_id = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]
    await _activate_plan(org_id, starter_price_id)

    # 1. Reserve usage
    r1 = await entitlement_service.reserve_usage(org_id, "ig.dm_sent", 1, "dm-key-1")
    assert r1.status is UsageEventStatus.RESERVED
    assert r1.reused is False

    # 2. Duplicate reservation retry -> returns exact original reservation
    r1_dup = await entitlement_service.reserve_usage(org_id, "ig.dm_sent", 1, "dm-key-1")
    assert r1_dup.reservation_id == r1.reservation_id
    assert r1_dup.reused is True

    ent = await entitlement_service.resolve_entitlement(org_id, "ig.dm_sent")
    assert ent.reserved_amount == 1
    assert ent.used_amount == 0
    assert ent.remaining_amount == 1999

    # 3. Commit + duplicate commit idempotency
    c1 = await entitlement_service.commit_usage(
        r1.reservation_id, "commit-1", org_id=org_id, external_reference_id="ig_mid_1"
    )
    assert c1.status is UsageEventStatus.COMMITTED
    assert c1.reused is False

    c1_dup = await entitlement_service.commit_usage(
        r1.reservation_id, "commit-1", org_id=org_id
    )
    assert c1_dup.reused is True

    # Cannot release an already committed reservation
    with pytest.raises(InvalidStateTransitionException):
        await entitlement_service.release_usage(
            r1.reservation_id, "release-after-commit", org_id=org_id
        )

    # 4. Reserve + Release + duplicate release idempotency
    r2 = await entitlement_service.reserve_usage(org_id, "ig.dm_sent", 2, "dm-key-2")
    rel = await entitlement_service.release_usage(
        r2.reservation_id, "release-2", org_id=org_id
    )
    assert rel.status is UsageEventStatus.RELEASED
    assert rel.reused is False
    rel_dup = await entitlement_service.release_usage(
        r2.reservation_id, "release-2", org_id=org_id
    )
    assert rel_dup.reused is True

    # Cannot commit a released reservation
    with pytest.raises(InvalidStateTransitionException):
        await entitlement_service.commit_usage(
            r2.reservation_id, "commit-after-release", org_id=org_id
        )

    ent_after = await entitlement_service.resolve_entitlement(org_id, "ig.dm_sent")
    assert ent_after.used_amount == 1
    assert ent_after.reserved_amount == 0

    # 5. Period boundary retry: even after subscription advances to a new period,
    # retrying dm-key-1 returns original reservation in the ORIGINAL period!
    new_start = r1.period_end
    new_end = new_start + timedelta(days=30)
    await db_pool.execute(
        """
        UPDATE org_subscriptions
        SET current_period_start = $2, current_period_end = $3
        WHERE org_id = $1 AND status = 'active'
        """,
        org_id,
        new_start,
        new_end,
    )
    retry_after_rollover = await entitlement_service.reserve_usage(
        org_id, "ig.dm_sent", 1, "dm-key-1", now=new_start + timedelta(hours=1)
    )
    assert retry_after_rollover.reservation_id == r1.reservation_id
    assert retry_after_rollover.period_start == r1.period_start
    assert retry_after_rollover.reused is True


async def test_concurrent_dm_reservations_never_exceed_quota(
    db_pool: asyncpg.Pool,
    org_factory,
    seed_catalog,
) -> None:
    org_id = await org_factory("Concurrent DM Org")
    starter_price_id = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]
    await _activate_plan(org_id, starter_price_id)

    # Set tight limit of 5 DMs via admin override
    await db_pool.execute(
        """
        INSERT INTO org_entitlement_overrides (org_id, feature_code, override_type, value, priority, reason, source_type)
        VALUES ($1, 'ig.dm_sent', 'set', 5, 100, 'concurrency test limit', 'admin')
        """,
        org_id,
    )
    await entitlement_cache.invalidate_org_entitlements(org_id)

    # Launch 15 concurrent workers requesting 1 DM each
    results = await asyncio.gather(
        *[
            entitlement_service.reserve_usage(
                org_id, "ig.dm_sent", 1, f"concurrent-dm-{i}"
            )
            for i in range(15)
        ],
        return_exceptions=True,
    )

    succeeded = [r for r in results if not isinstance(r, Exception)]
    quota_errors = [r for r in results if isinstance(r, QuotaExceededException)]

    assert len(succeeded) == 5
    assert len(quota_errors) == 10

    ent = await entitlement_service.resolve_entitlement(org_id, "ig.dm_sent")
    assert ent.reserved_amount == 5
    assert ent.remaining_amount == 0


async def test_concurrent_static_resource_creation_enforces_ig_accounts_limit(
    db_pool: asyncpg.Pool,
    org_factory,
    user_factory,
    seed_catalog,
) -> None:
    org_id = await org_factory("Concurrent IG Org")
    user = await user_factory(org_id=org_id, role="admin")
    # Starter allows exactly 1 Instagram account
    starter_price_id = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]
    await _activate_plan(org_id, starter_price_id)

    def _make_grant(idx: int) -> ConnectionGrant:
        return ConnectionGrant(
            login_setup=InstagramLoginSetup.INSTAGRAM_LOGIN,
            platform_account_id=f"ig_ext_{org_id.hex[:8]}_{idx}",
            access_token=f"secret_token_{idx}",
            token_type="instagram_user",
            issued_at=datetime.now(UTC),
            expires_at=datetime.now(UTC) + timedelta(days=60),
            username=f"creator_{idx}",
            account_name=f"Creator {idx}",
            business_id=None,
            grandted_permissions=("instagram_basic",),
        )

    results = await asyncio.gather(
        *[
            bridge.store_connected_account(
                org_id=org_id,
                connected_by_user_id=user["id"],
                grant=_make_grant(i),
            )
            for i in range(6)
        ],
        return_exceptions=True,
    )

    succeeded = [r for r in results if not isinstance(r, Exception)]
    quota_errors = [r for r in results if isinstance(r, QuotaExceededException)]

    assert len(succeeded) == 1
    assert len(quota_errors) == 5

    live_count = await db_pool.fetchval(
        "SELECT COUNT(*) FROM connected_accounts WHERE org_id = $1 AND status <> 'disconnected'",
        org_id,
    )
    assert live_count == 1


async def test_dm_dispatcher_commit_release_retain_and_celery_retry(
    db_pool: asyncpg.Pool,
    org_factory,
    user_factory,
    seed_catalog,
) -> None:
    org_id = await org_factory("DM Dispatch Org")
    user = await user_factory(org_id=org_id, role="admin")
    starter_price_id = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]
    await _activate_plan(org_id, starter_price_id)

    account_id = uuid4()
    await db_pool.execute(
        """
        INSERT INTO connected_accounts (
            id, org_id, connected_by_user_id, platform, platform_account_id,
            access_token_encrypted, status, auth_flow, token_type
        )
        VALUES ($1, $2, $3, 'instagram', $4, $5, 'active', 'instagram_login', 'instagram_user')
        """,
        account_id,
        org_id,
        user["id"],
        f"ig_acc_{account_id.hex[:8]}",
        encrypt_token("fake-access-token"),
    )

    # 1. Confirmed delivery -> commits usage
    ok_client = AsyncMock()
    ok_client.send_private_reply.return_value = SendResult(
        message_id="mid_ok_1", recipient_id="rcpt_1", usage_percent=5
    )
    outcome = await dispatch_instagram_dm(
        org_id=org_id,
        connected_account_id=account_id,
        idempotency_key="comment:c1",
        text="Hello!",
        comment_id="c1",
        client_factory=lambda **_: ok_client,
    )
    assert outcome.status is UsageEventStatus.COMMITTED
    assert outcome.message_id == "mid_ok_1"
    assert outcome.already_delivered is False

    # Celery retry of same comment -> idempotent skip, Meta NOT called again
    ok_client.send_private_reply.reset_mock()
    retry_outcome = await dispatch_instagram_dm(
        org_id=org_id,
        connected_account_id=account_id,
        idempotency_key="comment:c1",
        text="Hello!",
        comment_id="c1",
        client_factory=lambda **_: ok_client,
    )
    assert retry_outcome.already_delivered is True
    ok_client.send_private_reply.assert_not_called()

    # 2. Definitive failure -> releases reservation
    fail_client = AsyncMock()
    fail_client.send_private_reply.side_effect = MetaWindowClosedError("Window closed")
    with pytest.raises(MetaWindowClosedError):
        await dispatch_instagram_dm(
            org_id=org_id,
            connected_account_id=account_id,
            idempotency_key="comment:c2",
            text="Too late",
            comment_id="c2",
            client_factory=lambda **_: fail_client,
        )

    # 3. Uncertain outcome (transport timeout) -> RETAINS reservation
    uncertain_client = AsyncMock()
    uncertain_client.send_private_reply.side_effect = MetaTransportError("Read timeout")
    with pytest.raises(MetaTransportError):
        await dispatch_instagram_dm(
            org_id=org_id,
            connected_account_id=account_id,
            idempotency_key="comment:c3",
            text="Uncertain",
            comment_id="c3",
            client_factory=lambda **_: uncertain_client,
        )

    ent = await entitlement_service.resolve_entitlement(org_id, "ig.dm_sent")
    assert ent.used_amount == 1  # c1 committed
    assert ent.reserved_amount == 1  # c3 retained; c2 released


async def test_usage_reconciliation_repairs_drift_and_detects_stale_reservations(
    db_pool: asyncpg.Pool,
    org_factory,
    seed_catalog,
) -> None:
    org_id = await org_factory("Reconcile Org")
    starter_price_id = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]
    await _activate_plan(org_id, starter_price_id)

    r1 = await entitlement_service.reserve_usage(org_id, "ig.dm_sent", 3, "rec-1")
    await entitlement_service.commit_usage(r1.reservation_id, "rec-1-c", org_id=org_id)
    r2 = await entitlement_service.reserve_usage(org_id, "ig.dm_sent", 2, "rec-2")

    # Age r2 so reconciliation flags it as stale, and corrupt usage_periods counters
    await db_pool.execute(
        "UPDATE usage_events SET created_at = NOW() - INTERVAL '2 hours' WHERE id = $1",
        r2.reservation_id,
    )
    await db_pool.execute(
        "UPDATE usage_periods SET used_amount = 999, reserved_amount = 888 WHERE org_id = $1",
        org_id,
    )

    summary = await entitlement_service.reconcile_usage_periods()
    assert summary.periods_repaired >= 1
    assert summary.stale_reservations_found >= 1

    ent = await entitlement_service.resolve_entitlement(org_id, "ig.dm_sent")
    assert ent.used_amount == 3
    assert ent.reserved_amount == 2


async def test_automation_activation_static_limit_helper(
    db_pool: asyncpg.Pool,
    org_factory,
    seed_catalog,
) -> None:
    org_id = await org_factory("Automation Limit Org")
    # Starter allows 5 active automations
    starter_price_id = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]
    await _activate_plan(org_id, starter_price_id)

    async with transaction() as conn:
        ent = await enforce_automation_activation_limit(
            conn,
            org_id=org_id,
            count_active_automations=lambda _: asyncio.sleep(0, result=4),
            delta=1,
        )
        assert ent.limit == 5
        assert ent.remaining_amount == 1

    with pytest.raises(QuotaExceededException):
        async with transaction() as conn:
            await enforce_automation_activation_limit(
                conn,
                org_id=org_id,
                count_active_automations=lambda _: asyncio.sleep(0, result=5),
                delta=1,
            )


async def test_cross_tenant_usage_reservation_isolation(
    db_pool: asyncpg.Pool,
    org_factory,
    seed_catalog,
) -> None:
    from app.core.exceptions import NotFoundException

    org_a = await org_factory("Tenant A")
    org_b = await org_factory("Tenant B")
    starter_price_id = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]
    await _activate_plan(org_a, starter_price_id, key="sub-a")
    await _activate_plan(org_b, starter_price_id, key="sub-b")

    res_a = await entitlement_service.reserve_usage(org_a, "ig.dm_sent", 1, "tenant-key-1")

    # Org B MUST NOT be able to commit or release Org A's reservation
    with pytest.raises(NotFoundException):
        await entitlement_service.commit_usage(
            res_a.reservation_id, "steal-commit", org_id=org_b
        )
    with pytest.raises(NotFoundException):
        await entitlement_service.release_usage(
            res_a.reservation_id, "steal-release", org_id=org_b
        )

    # Org A's reservation remains intact and can be committed by Org A
    committed = await entitlement_service.commit_usage(
        res_a.reservation_id, "valid-commit", org_id=org_a
    )
    assert committed.status is UsageEventStatus.COMMITTED
