"""Integration tests verifying PostgreSQL constraints, foreign keys, triggers, and seed idempotency."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest


async def test_duplicate_active_subscriptions_prevented_but_history_allowed(
    db_pool: asyncpg.Pool,
    org_factory,
    seed_catalog,
) -> None:
    org_id = await org_factory("Constraint Org")
    starter_id = seed_catalog["plans"]["starter"]
    starter_price_id = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]
    now = datetime.now(UTC)

    # First active subscription succeeds
    sub1_id = uuid4()
    await db_pool.execute(
        """
        INSERT INTO org_subscriptions (
            id, org_id, plan_id, plan_price_id, status, provider,
            currency, amount, current_period_start, current_period_end
        )
        VALUES ($1, $2, $3, $4, 'active', 'mock', 'INR', 99900, $5, $6)
        """,
        sub1_id,
        org_id,
        starter_id,
        starter_price_id,
        now,
        now + timedelta(days=30),
    )

    # Second concurrent active/trialing/past_due subscription must fail
    for status in ("active", "trialing", "past_due"):
        with pytest.raises(asyncpg.UniqueViolationError):
            await db_pool.execute(
                """
                INSERT INTO org_subscriptions (
                    id, org_id, plan_id, plan_price_id, status, provider,
                    currency, amount, current_period_start, current_period_end
                )
                VALUES ($1, $2, $3, $4, $5, 'mock', 'INR', 99900, $6, $7)
                """,
                uuid4(),
                org_id,
                starter_id,
                starter_price_id,
                status,
                now,
                now + timedelta(days=30),
            )

    # After marking first canceled, inserting a new active subscription succeeds (history preserved)
    await db_pool.execute(
        "UPDATE org_subscriptions SET status = 'canceled' WHERE id = $1", sub1_id
    )
    await db_pool.execute(
        """
        INSERT INTO org_subscriptions (
            id, org_id, plan_id, plan_price_id, status, provider,
            currency, amount, current_period_start, current_period_end
        )
        VALUES ($1, $2, $3, $4, 'active', 'mock', 'INR', 99900, $5, $6)
        """,
        uuid4(),
        org_id,
        starter_id,
        starter_price_id,
        now,
        now + timedelta(days=30),
    )


async def test_mismatched_plan_and_price_and_invalid_period_blocked(
    db_pool: asyncpg.Pool,
    org_factory,
    seed_catalog,
) -> None:
    org_id = await org_factory("FK Check Org")
    starter_id = seed_catalog["plans"]["starter"]
    pro_price_id = seed_catalog["prices"][("pro", "INR", "monthly")]["id"]
    starter_price_id = seed_catalog["prices"][("starter", "INR", "monthly")]["id"]
    now = datetime.now(UTC)

    # Composite FK prevents pairing Starter plan with Pro price
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await db_pool.execute(
            """
            INSERT INTO org_subscriptions (
                id, org_id, plan_id, plan_price_id, status, provider,
                currency, amount, current_period_start, current_period_end
            )
            VALUES ($1, $2, $3, $4, 'active', 'mock', 'INR', 249900, $5, $6)
            """,
            uuid4(),
            org_id,
            starter_id,
            pro_price_id,
            now,
            now + timedelta(days=30),
        )

    # Period end <= period start rejected
    with pytest.raises(asyncpg.CheckViolationError):
        await db_pool.execute(
            """
            INSERT INTO org_subscriptions (
                id, org_id, plan_id, plan_price_id, status, provider,
                currency, amount, current_period_start, current_period_end
            )
            VALUES ($1, $2, $3, $4, 'active', 'mock', 'INR', 99900, $5, $6)
            """,
            uuid4(),
            org_id,
            starter_id,
            starter_price_id,
            now,
            now,
        )


async def test_plan_entitlements_usage_webhooks_topups_constraints(
    db_pool: asyncpg.Pool,
    org_factory,
    seed_catalog,
) -> None:
    org_id = await org_factory("Table Constraints Org")
    starter_id = seed_catalog["plans"]["starter"]
    now = datetime.now(UTC)

    # 1. Duplicate (plan_id, feature_code) blocked
    with pytest.raises(asyncpg.UniqueViolationError):
        await db_pool.execute(
            """
            INSERT INTO plan_entitlements (plan_id, feature_code, limit_value)
            VALUES ($1, 'ig.dm_sent', 1000)
            """,
            starter_id,
        )

    # 2. Invalid feature reference blocked
    with pytest.raises(asyncpg.ForeignKeyViolationError):
        await db_pool.execute(
            """
            INSERT INTO plan_entitlements (plan_id, feature_code, limit_value)
            VALUES ($1, 'nonexistent.feature', 10)
            """,
            starter_id,
        )

    # 3. Duplicate usage_periods & negative usage blocked
    await db_pool.execute(
        """
        INSERT INTO usage_periods (org_id, feature_code, period_start, period_end, used_amount, reserved_amount)
        VALUES ($1, 'ig.dm_sent', $2, $3, 5, 0)
        """,
        org_id,
        now,
        now + timedelta(days=30),
    )
    with pytest.raises(asyncpg.UniqueViolationError):
        await db_pool.execute(
            """
            INSERT INTO usage_periods (org_id, feature_code, period_start, period_end, used_amount, reserved_amount)
            VALUES ($1, 'ig.dm_sent', $2, $3, 0, 0)
            """,
            org_id,
            now,
            now + timedelta(days=30),
        )
    with pytest.raises(asyncpg.CheckViolationError):
        await db_pool.execute(
            "UPDATE usage_periods SET used_amount = -1 WHERE org_id = $1", org_id
        )

    # 4. Duplicate webhook (provider, provider_event_id) blocked
    evt_id = f"evt_{uuid4().hex}"
    await db_pool.execute(
        """
        INSERT INTO billing_webhook_events (provider, provider_event_id, event_type, payload)
        VALUES ('mock', $1, 'subscription.renewed', '{}'::jsonb)
        """,
        evt_id,
    )
    with pytest.raises(asyncpg.UniqueViolationError):
        await db_pool.execute(
            """
            INSERT INTO billing_webhook_events (provider, provider_event_id, event_type, payload)
            VALUES ('mock', $1, 'subscription.renewed', '{}'::jsonb)
            """,
            evt_id,
        )
    await db_pool.execute(
        "DELETE FROM billing_webhook_events WHERE provider_event_id = $1", evt_id
    )

    # 5. Top-up product referencing non-metered feature blocked by DB trigger
    with pytest.raises(asyncpg.CheckViolationError):
        await db_pool.execute(
            """
            INSERT INTO topup_products (feature_code, name, quantity, currency, amount, provider)
            VALUES ('ig.accounts', 'Invalid Static Topup', 5, 'INR', 10000, 'mock')
            """
        )

    # 6. Duplicate top-up purchase idempotency_key blocked
    topup_prod_id = seed_catalog["topups"]["mock_topup_ig_dm_1k_inr"]["id"]
    await db_pool.execute(
        """
        INSERT INTO topup_purchases (
            org_id, topup_product_id, provider, idempotency_key, status, quantity, amount, currency
        )
        VALUES ($1, $2, 'mock', 'idem-dup-1', 'pending', 1000, 29900, 'INR')
        """,
        org_id,
        topup_prod_id,
    )
    with pytest.raises(asyncpg.UniqueViolationError):
        await db_pool.execute(
            """
            INSERT INTO topup_purchases (
                org_id, topup_product_id, provider, idempotency_key, status, quantity, amount, currency
            )
            VALUES ($1, $2, 'mock', 'idem-dup-1', 'pending', 1000, 29900, 'INR')
            """,
            org_id,
            topup_prod_id,
        )

    # 7. Duplicate top-up grant override blocked by partial unique index
    ref_id = str(uuid4())
    await db_pool.execute(
        """
        INSERT INTO org_entitlement_overrides (
            org_id, feature_code, override_type, value, source_type, source_reference_id
        )
        VALUES ($1, 'ig.dm_sent', 'add', 1000, 'topup', $2)
        """,
        org_id,
        ref_id,
    )
    with pytest.raises(asyncpg.UniqueViolationError):
        await db_pool.execute(
            """
            INSERT INTO org_entitlement_overrides (
                org_id, feature_code, override_type, value, source_type, source_reference_id
            )
            VALUES ($1, 'ig.dm_sent', 'add', 1000, 'topup', $2)
            """,
            org_id,
            ref_id,
        )


async def test_seed_migration_is_idempotent(db_pool: asyncpg.Pool) -> None:
    seed_sql = (
        Path(__file__).resolve().parents[2]
        / "database"
        / "migrations"
        / "0019_billing_seed_initial_data.sql"
    ).read_text(encoding="utf-8")

    before_features = await db_pool.fetchval("SELECT COUNT(*) FROM features")
    before_plans = await db_pool.fetchval("SELECT COUNT(*) FROM plans")
    before_prices = await db_pool.fetchval("SELECT COUNT(*) FROM plan_prices")

    await db_pool.execute(seed_sql)

    assert await db_pool.fetchval("SELECT COUNT(*) FROM features") == before_features
    assert await db_pool.fetchval("SELECT COUNT(*) FROM plans") == before_plans
    assert await db_pool.fetchval("SELECT COUNT(*) FROM plan_prices") == before_prices
