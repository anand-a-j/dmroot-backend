"""
Raw SQL repository for entitlement resolution, overrides read, and atomic usage tracking.

Rules:
- Parameterized raw SQL only ($1, $2, ...).
- Tenant-scoped queries always filter by org_id.
- Functions accept DBExecutor; EntitlementService owns transactions.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import asyncpg

from app.core.database import DBExecutor


# ---------------------------------------------------------------------------
# Feature Registry
# ---------------------------------------------------------------------------


async def list_all_features(db: DBExecutor) -> list[asyncpg.Record]:
    return await db.fetch(
        """
        SELECT code, name, description, feature_type, reset_interval
        FROM features
        ORDER BY code
        """
    )


async def get_feature(db: DBExecutor, feature_code: str) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT code, name, description, feature_type, reset_interval
        FROM features
        WHERE code = $1
        """,
        feature_code,
    )


# ---------------------------------------------------------------------------
# Subscription & Base Plan Entitlements
# ---------------------------------------------------------------------------

_SUBSCRIPTION_SELECT = """
    SELECT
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
        pp.billing_interval AS billing_interval,
        pending_p.code AS pending_plan_code,
        pending_p.name AS pending_plan_name,
        pending_pp.billing_interval AS pending_billing_interval,
        pending_pp.currency AS pending_currency,
        pending_pp.amount AS pending_amount
    FROM org_subscriptions s
    JOIN plans p ON p.id = s.plan_id
    LEFT JOIN plan_prices pp ON pp.id = s.plan_price_id
    LEFT JOIN plans pending_p ON pending_p.id = s.pending_plan_id
    LEFT JOIN plan_prices pending_pp ON pending_pp.id = s.pending_plan_price_id
"""


async def get_current_subscription(
    db: DBExecutor,
    org_id: UUID,
) -> asyncpg.Record | None:
    """Return the org's single current subscription (trialing, active, or past_due)."""
    return await db.fetchrow(
        _SUBSCRIPTION_SELECT
        + """
        WHERE s.org_id = $1
          AND s.status IN ('trialing', 'active', 'past_due')
        ORDER BY s.created_at DESC
        LIMIT 1
        """,
        org_id,
    )


async def get_latest_subscription(
    db: DBExecutor,
    org_id: UUID,
) -> asyncpg.Record | None:
    """Return the most recent subscription (including canceled/expired) for billing summaries."""
    return await db.fetchrow(
        _SUBSCRIPTION_SELECT
        + """
        WHERE s.org_id = $1
        ORDER BY
            CASE WHEN s.status IN ('trialing', 'active', 'past_due') THEN 0 ELSE 1 END,
            s.created_at DESC
        LIMIT 1
        """,
        org_id,
    )


async def get_plan_entitlements(
    db: DBExecutor,
    plan_id: UUID,
) -> dict[str, int | None]:
    rows = await db.fetch(
        """
        SELECT feature_code, limit_value
        FROM plan_entitlements
        WHERE plan_id = $1
        """,
        plan_id,
    )
    return {row["feature_code"]: row["limit_value"] for row in rows}


async def get_plan_entitlement_for_feature(
    db: DBExecutor,
    plan_id: UUID,
    feature_code: str,
) -> tuple[bool, int | None]:
    """Return (exists, limit_value). Missing row returns (False, None)."""
    row = await db.fetchrow(
        """
        SELECT limit_value
        FROM plan_entitlements
        WHERE plan_id = $1
          AND feature_code = $2
        """,
        plan_id,
        feature_code,
    )
    if row is None:
        return False, None
    return True, row["limit_value"]


# ---------------------------------------------------------------------------
# Entitlement Overrides
# ---------------------------------------------------------------------------


async def list_active_overrides(
    db: DBExecutor,
    *,
    org_id: UUID,
    now: datetime,
    feature_code: str | None = None,
) -> list[asyncpg.Record]:
    """
    Fetch active overrides in deterministic precedence order:
    highest priority first, then newest created_at, then highest id.
    """
    if feature_code is not None:
        return await db.fetch(
            """
            SELECT
                id, org_id, feature_code, override_type, value,
                priority, reason, source_type, source_reference_id,
                expires_at, created_at, updated_at
            FROM org_entitlement_overrides
            WHERE org_id = $1
              AND feature_code = $2
              AND (expires_at IS NULL OR expires_at > $3)
            ORDER BY priority DESC, created_at DESC, id DESC
            """,
            org_id,
            feature_code,
            now,
        )

    return await db.fetch(
        """
        SELECT
            id, org_id, feature_code, override_type, value,
            priority, reason, source_type, source_reference_id,
            expires_at, created_at, updated_at
        FROM org_entitlement_overrides
        WHERE org_id = $1
          AND (expires_at IS NULL OR expires_at > $2)
        ORDER BY feature_code ASC, priority DESC, created_at DESC, id DESC
        """,
        org_id,
        now,
    )


async def list_recently_expired_override_orgs(
    db: DBExecutor,
    *,
    now: datetime,
    lookback: timedelta,
) -> list[UUID]:
    rows = await db.fetch(
        """
        SELECT DISTINCT org_id
        FROM org_entitlement_overrides
        WHERE expires_at IS NOT NULL
          AND expires_at <= $1
          AND expires_at >= $2
        """,
        now,
        now - lookback,
    )
    return [row["org_id"] for row in rows]


# ---------------------------------------------------------------------------
# Usage Periods & Usage Events (Atomic Reservation & Reconciliation)
# ---------------------------------------------------------------------------


async def get_usage_period(
    db: DBExecutor,
    *,
    org_id: UUID,
    feature_code: str,
    period_start: datetime,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT
            id, org_id, feature_code, period_start, period_end,
            used_amount, reserved_amount, created_at, updated_at
        FROM usage_periods
        WHERE org_id = $1
          AND feature_code = $2
          AND period_start = $3
        """,
        org_id,
        feature_code,
        period_start,
    )


async def list_usage_periods_for_org(
    db: DBExecutor,
    *,
    org_id: UUID,
    period_start: datetime,
) -> dict[str, asyncpg.Record]:
    rows = await db.fetch(
        """
        SELECT
            id, org_id, feature_code, period_start, period_end,
            used_amount, reserved_amount, created_at, updated_at
        FROM usage_periods
        WHERE org_id = $1
          AND period_start = $2
        """,
        org_id,
        period_start,
    )
    return {row["feature_code"]: row for row in rows}


async def ensure_and_lock_usage_period(
    db: DBExecutor,
    *,
    org_id: UUID,
    feature_code: str,
    period_start: datetime,
    period_end: datetime,
) -> asyncpg.Record:
    """
    Ensure the usage_periods row exists and lock it FOR UPDATE inside a transaction.
    Upsert-before-lock prevents concurrent first-event race conditions.
    """
    await db.execute(
        """
        INSERT INTO usage_periods (
            org_id, feature_code, period_start, period_end, used_amount, reserved_amount
        )
        VALUES ($1, $2, $3, $4, 0, 0)
        ON CONFLICT (org_id, feature_code, period_start) DO NOTHING
        """,
        org_id,
        feature_code,
        period_start,
        period_end,
    )
    row = await db.fetchrow(
        """
        SELECT
            id, org_id, feature_code, period_start, period_end,
            used_amount, reserved_amount, created_at, updated_at
        FROM usage_periods
        WHERE org_id = $1
          AND feature_code = $2
          AND period_start = $3
        FOR UPDATE
        """,
        org_id,
        feature_code,
        period_start,
    )
    if row is None:
        raise RuntimeError("Failed to lock usage period row")
    return row


async def lock_usage_period(
    db: DBExecutor,
    *,
    org_id: UUID,
    feature_code: str,
    period_start: datetime,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT
            id, org_id, feature_code, period_start, period_end,
            used_amount, reserved_amount, created_at, updated_at
        FROM usage_periods
        WHERE org_id = $1
          AND feature_code = $2
          AND period_start = $3
        FOR UPDATE
        """,
        org_id,
        feature_code,
        period_start,
    )


async def get_usage_event_by_idempotency_key(
    db: DBExecutor,
    *,
    org_id: UUID,
    idempotency_key: str,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT
            id, org_id, feature_code, amount, idempotency_key,
            period_start, period_end, reservation_id, status,
            external_reference_id, created_at, updated_at
        FROM usage_events
        WHERE org_id = $1
          AND idempotency_key = $2
        """,
        org_id,
        idempotency_key,
    )


async def get_usage_event_routing(
    db: DBExecutor,
    *,
    reservation_id: UUID,
) -> asyncpg.Record | None:
    """Read immutable routing columns so callers lock usage_periods before usage_events."""
    return await db.fetchrow(
        """
        SELECT id, org_id, feature_code, period_start, period_end
        FROM usage_events
        WHERE id = $1
        """,
        reservation_id,
    )


async def lock_usage_event_by_id(
    db: DBExecutor,
    *,
    reservation_id: UUID,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT
            id, org_id, feature_code, amount, idempotency_key,
            period_start, period_end, reservation_id, status,
            external_reference_id, created_at, updated_at
        FROM usage_events
        WHERE id = $1
        FOR UPDATE
        """,
        reservation_id,
    )


async def insert_usage_event(
    db: DBExecutor,
    *,
    event_id: UUID,
    org_id: UUID,
    feature_code: str,
    amount: int,
    idempotency_key: str,
    period_start: datetime,
    period_end: datetime,
    reservation_id: UUID | None,
    status: str,
    external_reference_id: str | None = None,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        INSERT INTO usage_events (
            id, org_id, feature_code, amount, idempotency_key,
            period_start, period_end, reservation_id, status, external_reference_id
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
        ON CONFLICT (org_id, idempotency_key) DO NOTHING
        RETURNING
            id, org_id, feature_code, amount, idempotency_key,
            period_start, period_end, reservation_id, status,
            external_reference_id, created_at, updated_at
        """,
        event_id,
        org_id,
        feature_code,
        amount,
        idempotency_key,
        period_start,
        period_end,
        reservation_id,
        status,
        external_reference_id,
    )


async def update_usage_event_status(
    db: DBExecutor,
    *,
    event_id: UUID,
    status: str,
    external_reference_id: str | None = None,
) -> asyncpg.Record:
    row = await db.fetchrow(
        """
        UPDATE usage_events
        SET status = $2,
            external_reference_id = COALESCE($3, external_reference_id)
        WHERE id = $1
        RETURNING
            id, org_id, feature_code, amount, idempotency_key,
            period_start, period_end, reservation_id, status,
            external_reference_id, created_at, updated_at
        """,
        event_id,
        status,
        external_reference_id,
    )
    if row is None:
        raise RuntimeError("Failed to update usage event status")
    return row


async def add_usage_period_reserved(
    db: DBExecutor,
    *,
    org_id: UUID,
    feature_code: str,
    period_start: datetime,
    amount: int,
) -> None:
    await db.execute(
        """
        UPDATE usage_periods
        SET reserved_amount = reserved_amount + $4
        WHERE org_id = $1
          AND feature_code = $2
          AND period_start = $3
        """,
        org_id,
        feature_code,
        period_start,
        amount,
    )


async def commit_usage_period_reservation(
    db: DBExecutor,
    *,
    org_id: UUID,
    feature_code: str,
    period_start: datetime,
    amount: int,
) -> None:
    await db.execute(
        """
        UPDATE usage_periods
        SET reserved_amount = reserved_amount - $4,
            used_amount = used_amount + $4
        WHERE org_id = $1
          AND feature_code = $2
          AND period_start = $3
        """,
        org_id,
        feature_code,
        period_start,
        amount,
    )


async def release_usage_period_reservation(
    db: DBExecutor,
    *,
    org_id: UUID,
    feature_code: str,
    period_start: datetime,
    amount: int,
) -> None:
    await db.execute(
        """
        UPDATE usage_periods
        SET reserved_amount = reserved_amount - $4
        WHERE org_id = $1
          AND feature_code = $2
          AND period_start = $3
        """,
        org_id,
        feature_code,
        period_start,
        amount,
    )


async def add_usage_period_used(
    db: DBExecutor,
    *,
    org_id: UUID,
    feature_code: str,
    period_start: datetime,
    amount: int,
) -> None:
    await db.execute(
        """
        UPDATE usage_periods
        SET used_amount = used_amount + $4
        WHERE org_id = $1
          AND feature_code = $2
          AND period_start = $3
        """,
        org_id,
        feature_code,
        period_start,
        amount,
    )


# ---------------------------------------------------------------------------
# Static Resource Transactional Locking
# ---------------------------------------------------------------------------


async def acquire_static_limit_lock(
    db: DBExecutor,
    *,
    org_id: UUID,
    feature_code: str,
) -> None:
    """
    Acquire a transaction-scoped advisory lock for (org_id, feature_code).
    Automatically released on COMMIT or ROLLBACK.
    """
    lock_namespace = f"dmroot:static_limit:{org_id}:{feature_code}"
    await db.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        lock_namespace,
    )


# ---------------------------------------------------------------------------
# Reconciliation Queries
# ---------------------------------------------------------------------------


async def list_usage_periods_for_reconciliation(
    db: DBExecutor,
    *,
    limit: int = 500,
) -> list[asyncpg.Record]:
    return await db.fetch(
        """
        SELECT
            id, org_id, feature_code, period_start, period_end,
            used_amount, reserved_amount
        FROM usage_periods
        ORDER BY updated_at DESC
        LIMIT $1
        """,
        limit,
    )


async def sum_usage_events_for_period(
    db: DBExecutor,
    *,
    org_id: UUID,
    feature_code: str,
    period_start: datetime,
) -> dict[str, int]:
    row = await db.fetchrow(
        """
        SELECT
            COALESCE(SUM(amount) FILTER (WHERE status = 'committed'), 0) AS committed_total,
            COALESCE(SUM(amount) FILTER (WHERE status = 'reserved'), 0) AS reserved_total
        FROM usage_events
        WHERE org_id = $1
          AND feature_code = $2
          AND period_start = $3
        """,
        org_id,
        feature_code,
        period_start,
    )
    if row is None:
        return {"committed_total": 0, "reserved_total": 0}
    return {
        "committed_total": int(row["committed_total"]),
        "reserved_total": int(row["reserved_total"]),
    }


async def repair_usage_period_totals(
    db: DBExecutor,
    *,
    org_id: UUID,
    feature_code: str,
    period_start: datetime,
    used_amount: int,
    reserved_amount: int,
) -> None:
    await db.execute(
        """
        UPDATE usage_periods
        SET used_amount = $4,
            reserved_amount = $5
        WHERE org_id = $1
          AND feature_code = $2
          AND period_start = $3
        """,
        org_id,
        feature_code,
        period_start,
        used_amount,
        reserved_amount,
    )


async def list_stale_reservations(
    db: DBExecutor,
    *,
    cutoff: datetime,
    limit: int = 500,
) -> list[asyncpg.Record]:
    return await db.fetch(
        """
        SELECT
            id, org_id, feature_code, amount, period_start, period_end,
            idempotency_key, created_at
        FROM usage_events
        WHERE status = 'reserved'
          AND created_at < $1
        ORDER BY created_at ASC
        LIMIT $2
        """,
        cutoff,
        limit,
    )
