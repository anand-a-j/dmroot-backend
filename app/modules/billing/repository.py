"""
Raw SQL repository for billing catalog, subscriptions, overrides, top-ups, and webhooks.

Rules:
- Parameterized raw SQL only ($1, $2, ...).
- Tenant-scoped operations filter by org_id.
- Functions accept DBExecutor; BillingService owns all transactions.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import asyncpg

from app.core.database import DBExecutor


# ---------------------------------------------------------------------------
# Organizations & Catalog Lookups
# ---------------------------------------------------------------------------


async def organization_exists(db: DBExecutor, org_id: UUID) -> bool:
    val = await db.fetchval(
        """
        SELECT 1
        FROM organizations
        WHERE id = $1
          AND deleted_at IS NULL
        """,
        org_id,
    )
    return val is not None


async def list_public_plans(db: DBExecutor) -> list[asyncpg.Record]:
    return await db.fetch(
        """
        SELECT id, code, name, description, is_public, is_active
        FROM plans
        WHERE is_public = TRUE
          AND is_active = TRUE
        ORDER BY created_at ASC, code ASC
        """
    )


async def list_active_prices_for_plans(
    db: DBExecutor,
    *,
    plan_ids: list[UUID],
    currency: str | None = None,
) -> list[asyncpg.Record]:
    if not plan_ids:
        return []
    if currency is not None:
        return await db.fetch(
            """
            SELECT id, plan_id, currency, amount, billing_interval, provider, provider_price_id
            FROM plan_prices
            WHERE plan_id = ANY($1::uuid[])
              AND is_active = TRUE
              AND currency = $2
            ORDER BY amount ASC, billing_interval ASC
            """,
            plan_ids,
            currency,
        )
    return await db.fetch(
        """
        SELECT id, plan_id, currency, amount, billing_interval, provider, provider_price_id
        FROM plan_prices
        WHERE plan_id = ANY($1::uuid[])
          AND is_active = TRUE
        ORDER BY currency ASC, amount ASC, billing_interval ASC
        """,
        plan_ids,
    )


async def list_entitlements_for_plans(
    db: DBExecutor,
    *,
    plan_ids: list[UUID],
) -> list[asyncpg.Record]:
    if not plan_ids:
        return []
    return await db.fetch(
        """
        SELECT
            pe.plan_id,
            pe.feature_code,
            pe.limit_value,
            f.name AS feature_name,
            f.description AS feature_description,
            f.feature_type
        FROM plan_entitlements pe
        JOIN features f ON f.code = pe.feature_code
        WHERE pe.plan_id = ANY($1::uuid[])
        ORDER BY pe.feature_code ASC
        """,
        plan_ids,
    )


async def get_plan_by_id(db: DBExecutor, plan_id: UUID) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT id, code, name, description, is_public, is_active
        FROM plans
        WHERE id = $1
        """,
        plan_id,
    )


async def get_plan_by_code(db: DBExecutor, code: str) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT id, code, name, description, is_public, is_active
        FROM plans
        WHERE code = $1
        """,
        code,
    )


async def get_plan_price_with_plan(
    db: DBExecutor,
    plan_price_id: UUID,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT
            pp.id,
            pp.plan_id,
            pp.currency,
            pp.amount,
            pp.billing_interval,
            pp.provider,
            pp.provider_price_id,
            pp.is_active AS price_is_active,
            p.code AS plan_code,
            p.name AS plan_name,
            p.is_public AS plan_is_public,
            p.is_active AS plan_is_active
        FROM plan_prices pp
        JOIN plans p ON p.id = pp.plan_id
        WHERE pp.id = $1
        """,
        plan_price_id,
    )


async def get_feature(db: DBExecutor, feature_code: str) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT code, name, feature_type, reset_interval
        FROM features
        WHERE code = $1
        """,
        feature_code,
    )


async def get_topup_product_by_id(
    db: DBExecutor,
    product_id: UUID,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT
            tp.id,
            tp.feature_code,
            tp.name,
            tp.description,
            tp.quantity,
            tp.currency,
            tp.amount,
            tp.provider,
            tp.provider_product_id,
            tp.is_active,
            f.feature_type
        FROM topup_products tp
        JOIN features f ON f.code = tp.feature_code
        WHERE tp.id = $1
        """,
        product_id,
    )


# ---------------------------------------------------------------------------
# Subscriptions (Row-Locked State Transitions)
# ---------------------------------------------------------------------------

_SUB_COLUMNS = """
    s.id,
    s.org_id,
    s.plan_id,
    s.plan_price_id,
    s.pending_plan_id,
    s.pending_plan_price_id,
    s.status,
    s.provider,
    s.provider_subscription_id,
    s.currency,
    s.amount,
    s.current_period_start,
    s.current_period_end,
    s.cancel_at_period_end,
    s.canceled_at,
    s.created_at,
    s.updated_at,
    p.code AS plan_code,
    p.name AS plan_name,
    pp.billing_interval AS billing_interval
"""

_SUB_FROM = """
    FROM org_subscriptions s
    JOIN plans p ON p.id = s.plan_id
    LEFT JOIN plan_prices pp ON pp.id = s.plan_price_id
"""


async def lock_current_subscription(
    db: DBExecutor,
    org_id: UUID,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        f"""
        SELECT {_SUB_COLUMNS}
        {_SUB_FROM}
        WHERE s.org_id = $1
          AND s.status IN ('trialing', 'active', 'past_due')
        ORDER BY s.created_at DESC
        LIMIT 1
        FOR UPDATE OF s
        """,
        org_id,
    )


async def lock_subscription_by_id(
    db: DBExecutor,
    subscription_id: UUID,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        f"""
        SELECT {_SUB_COLUMNS}
        {_SUB_FROM}
        WHERE s.id = $1
        FOR UPDATE OF s
        """,
        subscription_id,
    )


async def lock_subscription_by_provider_id(
    db: DBExecutor,
    *,
    provider: str,
    provider_subscription_id: str,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        f"""
        SELECT {_SUB_COLUMNS}
        {_SUB_FROM}
        WHERE s.provider = $1
          AND s.provider_subscription_id = $2
        FOR UPDATE OF s
        """,
        provider,
        provider_subscription_id,
    )


async def get_subscription_by_org_and_provider_id(
    db: DBExecutor,
    *,
    org_id: UUID,
    provider: str,
    provider_subscription_id: str,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        f"""
        SELECT {_SUB_COLUMNS}
        {_SUB_FROM}
        WHERE s.org_id = $1
          AND s.provider = $2
          AND s.provider_subscription_id = $3
        """,
        org_id,
        provider,
        provider_subscription_id,
    )


async def insert_subscription(
    db: DBExecutor,
    *,
    org_id: UUID,
    plan_id: UUID,
    plan_price_id: UUID | None,
    status: str,
    provider: str,
    provider_subscription_id: str | None,
    currency: str,
    amount: int,
    current_period_start: datetime,
    current_period_end: datetime,
) -> asyncpg.Record:
    sub_id = uuid4()
    row = await db.fetchrow(
        """
        INSERT INTO org_subscriptions (
            id, org_id, plan_id, plan_price_id, status, provider,
            provider_subscription_id, currency, amount,
            current_period_start, current_period_end, cancel_at_period_end
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, FALSE)
        RETURNING id
        """,
        sub_id,
        org_id,
        plan_id,
        plan_price_id,
        status,
        provider,
        provider_subscription_id,
        currency,
        amount,
        current_period_start,
        current_period_end,
    )
    assert row is not None
    loaded = await lock_subscription_by_id(db, row["id"])
    assert loaded is not None
    return loaded


async def update_subscription_upgrade_or_convert(
    db: DBExecutor,
    *,
    subscription_id: UUID,
    plan_id: UUID,
    plan_price_id: UUID | None,
    status: str,
    provider: str,
    provider_subscription_id: str | None,
    currency: str,
    amount: int,
    current_period_start: datetime,
    current_period_end: datetime,
) -> asyncpg.Record:
    await db.execute(
        """
        UPDATE org_subscriptions
        SET plan_id = $2,
            plan_price_id = $3,
            pending_plan_id = NULL,
            pending_plan_price_id = NULL,
            status = $4,
            provider = $5,
            provider_subscription_id = COALESCE($6, provider_subscription_id),
            currency = $7,
            amount = $8,
            current_period_start = $9,
            current_period_end = $10,
            cancel_at_period_end = FALSE,
            canceled_at = NULL
        WHERE id = $1
        """,
        subscription_id,
        plan_id,
        plan_price_id,
        status,
        provider,
        provider_subscription_id,
        currency,
        amount,
        current_period_start,
        current_period_end,
    )
    loaded = await lock_subscription_by_id(db, subscription_id)
    assert loaded is not None
    return loaded


async def set_subscription_pending_plan(
    db: DBExecutor,
    *,
    subscription_id: UUID,
    pending_plan_id: UUID,
    pending_plan_price_id: UUID,
) -> asyncpg.Record:
    await db.execute(
        """
        UPDATE org_subscriptions
        SET pending_plan_id = $2,
            pending_plan_price_id = $3
        WHERE id = $1
        """,
        subscription_id,
        pending_plan_id,
        pending_plan_price_id,
    )
    loaded = await lock_subscription_by_id(db, subscription_id)
    assert loaded is not None
    return loaded


async def schedule_subscription_cancel(
    db: DBExecutor,
    *,
    subscription_id: UUID,
    canceled_at: datetime,
) -> asyncpg.Record:
    """Schedule cancellation at period end; cancellation clears any pending downgrade."""
    await db.execute(
        """
        UPDATE org_subscriptions
        SET cancel_at_period_end = TRUE,
            canceled_at = COALESCE(canceled_at, $2),
            pending_plan_id = NULL,
            pending_plan_price_id = NULL
        WHERE id = $1
        """,
        subscription_id,
        canceled_at,
    )
    loaded = await lock_subscription_by_id(db, subscription_id)
    assert loaded is not None
    return loaded


async def transition_subscription_status(
    db: DBExecutor,
    *,
    subscription_id: UUID,
    status: str,
    clear_pending: bool = False,
    canceled_at: datetime | None = None,
    current_period_start: datetime | None = None,
    current_period_end: datetime | None = None,
) -> asyncpg.Record:
    await db.execute(
        """
        UPDATE org_subscriptions
        SET status = $2,
            pending_plan_id = CASE WHEN $3 THEN NULL ELSE pending_plan_id END,
            pending_plan_price_id = CASE WHEN $3 THEN NULL ELSE pending_plan_price_id END,
            canceled_at = COALESCE($4, canceled_at),
            current_period_start = COALESCE($5, current_period_start),
            current_period_end = COALESCE($6, current_period_end)
        WHERE id = $1
        """,
        subscription_id,
        status,
        clear_pending,
        canceled_at,
        current_period_start,
        current_period_end,
    )
    loaded = await lock_subscription_by_id(db, subscription_id)
    assert loaded is not None
    return loaded


async def renew_and_apply_plan(
    db: DBExecutor,
    *,
    subscription_id: UUID,
    plan_id: UUID,
    plan_price_id: UUID | None,
    currency: str,
    amount: int,
    new_period_start: datetime,
    new_period_end: datetime,
) -> asyncpg.Record:
    await db.execute(
        """
        UPDATE org_subscriptions
        SET status = 'active',
            plan_id = $2,
            plan_price_id = $3,
            pending_plan_id = NULL,
            pending_plan_price_id = NULL,
            currency = $4,
            amount = $5,
            current_period_start = $6,
            current_period_end = $7,
            cancel_at_period_end = FALSE
        WHERE id = $1
        """,
        subscription_id,
        plan_id,
        plan_price_id,
        currency,
        amount,
        new_period_start,
        new_period_end,
    )
    loaded = await lock_subscription_by_id(db, subscription_id)
    assert loaded is not None
    return loaded


async def list_expired_subscription_ids(
    db: DBExecutor,
    *,
    now: datetime,
    grace_period_days: int,
    limit: int = 200,
) -> list[UUID]:
    grace_cutoff = now - timedelta(days=grace_period_days)
    rows = await db.fetch(
        """
        SELECT id
        FROM org_subscriptions
        WHERE (
            status = 'trialing'
            AND current_period_end <= $1
        )
        OR (
            status = 'active'
            AND current_period_end <= $1
            AND (cancel_at_period_end = TRUE OR pending_plan_id IS NULL)
        )
        OR (
            status = 'past_due'
            AND current_period_end <= $2
        )
        ORDER BY current_period_end ASC
        LIMIT $3
        """,
        now,
        grace_cutoff,
        limit,
    )
    return [row["id"] for row in rows]


async def list_due_pending_plan_change_ids(
    db: DBExecutor,
    *,
    now: datetime,
    limit: int = 200,
) -> list[UUID]:
    rows = await db.fetch(
        """
        SELECT id
        FROM org_subscriptions
        WHERE status IN ('trialing', 'active')
          AND pending_plan_id IS NOT NULL
          AND current_period_end <= $1
        ORDER BY current_period_end ASC
        LIMIT $2
        """,
        now,
        limit,
    )
    return [row["id"] for row in rows]


# ---------------------------------------------------------------------------
# Entitlement Overrides (Write Operations)
# ---------------------------------------------------------------------------


async def insert_entitlement_override(
    db: DBExecutor,
    *,
    org_id: UUID,
    feature_code: str,
    override_type: str,
    value: int | None,
    priority: int,
    reason: str,
    source_type: str,
    source_reference_id: str | None,
    expires_at: datetime | None,
) -> asyncpg.Record | None:
    if source_type == "topup" and source_reference_id is not None:
        return await db.fetchrow(
            """
            INSERT INTO org_entitlement_overrides (
                id, org_id, feature_code, override_type, value, priority,
                reason, source_type, source_reference_id, expires_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            ON CONFLICT (org_id, feature_code, source_type, source_reference_id)
                WHERE source_type = 'topup' AND source_reference_id IS NOT NULL
            DO NOTHING
            RETURNING id, org_id, feature_code, override_type, value,
                      priority, reason, source_type, source_reference_id, expires_at
            """,
            uuid4(),
            org_id,
            feature_code,
            override_type,
            value,
            priority,
            reason,
            source_type,
            source_reference_id,
            expires_at,
        )

    return await db.fetchrow(
        """
        INSERT INTO org_entitlement_overrides (
            id, org_id, feature_code, override_type, value, priority,
            reason, source_type, source_reference_id, expires_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
        RETURNING id, org_id, feature_code, override_type, value,
                  priority, reason, source_type, source_reference_id, expires_at
        """,
        uuid4(),
        org_id,
        feature_code,
        override_type,
        value,
        priority,
        reason,
        source_type,
        source_reference_id,
        expires_at,
    )


async def expire_topup_override(
    db: DBExecutor,
    *,
    org_id: UUID,
    topup_purchase_id: UUID,
    now: datetime,
) -> int:
    val = await db.fetchval(
        """
        WITH updated AS (
            UPDATE org_entitlement_overrides
            SET expires_at = LEAST(COALESCE(expires_at, $3), $3)
            WHERE org_id = $1
              AND source_type = 'topup'
              AND source_reference_id = $2
              AND (expires_at IS NULL OR expires_at > $3)
            RETURNING 1
        )
        SELECT count(*) FROM updated
        """,
        org_id,
        str(topup_purchase_id),
        now,
    )
    return int(val or 0)


async def revoke_org_overrides(
    db: DBExecutor,
    *,
    org_id: UUID,
    now: datetime,
    feature_code: str | None = None,
    override_id: UUID | None = None,
) -> int:
    if override_id is not None:
        val = await db.fetchval(
            """
            WITH updated AS (
                UPDATE org_entitlement_overrides
                SET expires_at = $3
                WHERE id = $1
                  AND org_id = $2
                  AND (expires_at IS NULL OR expires_at > $3)
                RETURNING 1
            )
            SELECT count(*) FROM updated
            """,
            override_id,
            org_id,
            now,
        )
        return int(val or 0)

    if feature_code is not None:
        val = await db.fetchval(
            """
            WITH updated AS (
                UPDATE org_entitlement_overrides
                SET expires_at = $3
                WHERE org_id = $1
                  AND feature_code = $2
                  AND (expires_at IS NULL OR expires_at > $3)
                RETURNING 1
            )
            SELECT count(*) FROM updated
            """,
            org_id,
            feature_code,
            now,
        )
        return int(val or 0)

    val = await db.fetchval(
        """
        WITH updated AS (
            UPDATE org_entitlement_overrides
            SET expires_at = $2
            WHERE org_id = $1
              AND (expires_at IS NULL OR expires_at > $2)
            RETURNING 1
        )
        SELECT count(*) FROM updated
        """,
        org_id,
        now,
    )
    return int(val or 0)


# ---------------------------------------------------------------------------
# Top-Up Purchases
# ---------------------------------------------------------------------------


async def get_topup_purchase_by_idempotency(
    db: DBExecutor,
    *,
    org_id: UUID,
    idempotency_key: str,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT
            tp.id, tp.org_id, tp.topup_product_id, tp.provider,
            tp.provider_payment_id, tp.idempotency_key, tp.status,
            tp.quantity, tp.amount, tp.currency, tp.expires_at,
            tp.created_at, tp.updated_at,
            prod.feature_code
        FROM topup_purchases tp
        JOIN topup_products prod ON prod.id = tp.topup_product_id
        WHERE tp.org_id = $1
          AND tp.idempotency_key = $2
        """,
        org_id,
        idempotency_key,
    )


async def insert_topup_purchase(
    db: DBExecutor,
    *,
    org_id: UUID,
    topup_product_id: UUID,
    provider: str,
    idempotency_key: str,
    quantity: int,
    amount: int,
    currency: str,
    expires_at: datetime | None,
) -> asyncpg.Record | None:
    row = await db.fetchrow(
        """
        INSERT INTO topup_purchases (
            id, org_id, topup_product_id, provider, idempotency_key,
            status, quantity, amount, currency, expires_at
        )
        VALUES ($1, $2, $3, $4, $5, 'pending', $6, $7, $8, $9)
        ON CONFLICT (org_id, idempotency_key) DO NOTHING
        RETURNING id
        """,
        uuid4(),
        org_id,
        topup_product_id,
        provider,
        idempotency_key,
        quantity,
        amount,
        currency,
        expires_at,
    )
    if row is None:
        return None
    return await lock_topup_purchase_by_id(db, row["id"])


async def lock_topup_purchase_by_id(
    db: DBExecutor,
    purchase_id: UUID,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT
            tp.id, tp.org_id, tp.topup_product_id, tp.provider,
            tp.provider_payment_id, tp.idempotency_key, tp.status,
            tp.quantity, tp.amount, tp.currency, tp.expires_at,
            tp.created_at, tp.updated_at,
            prod.feature_code
        FROM topup_purchases tp
        JOIN topup_products prod ON prod.id = tp.topup_product_id
        WHERE tp.id = $1
        FOR UPDATE OF tp
        """,
        purchase_id,
    )


async def lock_topup_purchase_by_provider_payment_id(
    db: DBExecutor,
    *,
    provider: str,
    provider_payment_id: str,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT
            tp.id, tp.org_id, tp.topup_product_id, tp.provider,
            tp.provider_payment_id, tp.idempotency_key, tp.status,
            tp.quantity, tp.amount, tp.currency, tp.expires_at,
            tp.created_at, tp.updated_at,
            prod.feature_code
        FROM topup_purchases tp
        JOIN topup_products prod ON prod.id = tp.topup_product_id
        WHERE tp.provider = $1
          AND tp.provider_payment_id = $2
        FOR UPDATE OF tp
        """,
        provider,
        provider_payment_id,
    )


async def update_topup_purchase_status(
    db: DBExecutor,
    *,
    purchase_id: UUID,
    status: str,
    provider_payment_id: str | None = None,
    expires_at: datetime | None = None,
) -> asyncpg.Record:
    await db.execute(
        """
        UPDATE topup_purchases
        SET status = $2,
            provider_payment_id = COALESCE($3, provider_payment_id),
            expires_at = COALESCE($4, expires_at)
        WHERE id = $1
        """,
        purchase_id,
        status,
        provider_payment_id,
        expires_at,
    )
    loaded = await lock_topup_purchase_by_id(db, purchase_id)
    assert loaded is not None
    return loaded


# ---------------------------------------------------------------------------
# Billing Webhook Events
# ---------------------------------------------------------------------------


async def insert_webhook_event(
    db: DBExecutor,
    *,
    provider: str,
    provider_event_id: str,
    event_type: str,
    payload: dict[str, Any],
    provider_event_created_at: datetime | None,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        INSERT INTO billing_webhook_events (
            id, provider, provider_event_id, event_type, status,
            payload, attempt_count, provider_event_created_at
        )
        VALUES ($1, $2, $3, $4, 'received', $5::text::jsonb, 0, $6)
        ON CONFLICT (provider, provider_event_id) DO NOTHING
        RETURNING
            id, provider, provider_event_id, event_type, status,
            payload::text AS payload, failure_reason, attempt_count,
            provider_event_created_at, processed_at, created_at, updated_at
        """,
        uuid4(),
        provider,
        provider_event_id,
        event_type,
        json.dumps(payload),
        provider_event_created_at,
    )


async def get_webhook_event_by_provider_id(
    db: DBExecutor,
    *,
    provider: str,
    provider_event_id: str,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT
            id, provider, provider_event_id, event_type, status,
            payload::text AS payload, failure_reason, attempt_count,
            provider_event_created_at, processed_at, created_at, updated_at
        FROM billing_webhook_events
        WHERE provider = $1
          AND provider_event_id = $2
        """,
        provider,
        provider_event_id,
    )


async def lock_webhook_event_by_id(
    db: DBExecutor,
    event_id: UUID,
    *,
    skip_locked: bool = False,
) -> asyncpg.Record | None:
    lock_clause = "FOR UPDATE SKIP LOCKED" if skip_locked else "FOR UPDATE"
    return await db.fetchrow(
        f"""
        SELECT
            id, provider, provider_event_id, event_type, status,
            payload::text AS payload, failure_reason, attempt_count,
            provider_event_created_at, processed_at, created_at, updated_at
        FROM billing_webhook_events
        WHERE id = $1
        {lock_clause}
        """,
        event_id,
    )


async def mark_webhook_processing(db: DBExecutor, event_id: UUID) -> None:
    await db.execute(
        """
        UPDATE billing_webhook_events
        SET status = 'processing',
            attempt_count = attempt_count + 1
        WHERE id = $1
        """,
        event_id,
    )


async def mark_webhook_processed(
    db: DBExecutor,
    *,
    event_id: UUID,
    processed_at: datetime,
) -> None:
    await db.execute(
        """
        UPDATE billing_webhook_events
        SET status = 'processed',
            failure_reason = NULL,
            processed_at = $2
        WHERE id = $1
        """,
        event_id,
        processed_at,
    )


async def mark_webhook_failed(
    db: DBExecutor,
    *,
    event_id: UUID,
    failure_reason: str,
) -> None:
    await db.execute(
        """
        UPDATE billing_webhook_events
        SET status = 'failed',
            attempt_count = attempt_count + 1,
            failure_reason = LEFT($2, 500)
        WHERE id = $1
          AND status <> 'processed'
        """,
        event_id,
        failure_reason,
    )


async def has_newer_processed_event(
    db: DBExecutor,
    *,
    provider: str,
    provider_subscription_id: str,
    event_created_at: datetime,
    exclude_event_id: UUID,
) -> bool:
    val = await db.fetchval(
        """
        SELECT 1
        FROM billing_webhook_events
        WHERE provider = $1
          AND status = 'processed'
          AND id <> $4
          AND provider_event_created_at IS NOT NULL
          AND provider_event_created_at > $3
          AND payload->'data'->>'provider_subscription_id' = $2
        LIMIT 1
        """,
        provider,
        provider_subscription_id,
        event_created_at,
        exclude_event_id,
    )
    return val is not None


async def list_retryable_failed_webhook_ids(
    db: DBExecutor,
    *,
    max_retries: int,
    limit: int = 50,
) -> list[UUID]:
    rows = await db.fetch(
        """
        SELECT id
        FROM billing_webhook_events
        WHERE status IN ('received', 'failed')
          AND attempt_count < $1
        ORDER BY updated_at ASC
        LIMIT $2
        """,
        max_retries,
        limit,
    )
    return [row["id"] for row in rows]
