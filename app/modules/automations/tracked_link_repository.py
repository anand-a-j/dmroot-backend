"""Parameterized raw SQL repository for `automation_tracked_links`."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import asyncpg

from app.core.database import DBExecutor


async def get_or_create_tracked_link(
    db: DBExecutor,
    *,
    org_id: UUID,
    automation_id: UUID,
    execution_id: UUID,
    connected_account_id: UUID,
    platform: str,
    step_id: str,
    destination_url: str,
    ttl_days: int = 90,
) -> asyncpg.Record:
    """
    Idempotently create (or fetch existing) tracked short link for one execution step.
    Retries on the same step always reuse the exact same `short_code`.
    """
    existing = await db.fetchrow(
        """
        SELECT id, short_code, destination_url, first_clicked_at, click_count
        FROM automation_tracked_links
        WHERE execution_id = $1
          AND step_id = $2
        """,
        execution_id,
        step_id,
    )
    if existing is not None:
        return existing

    expires_at = datetime.now(UTC) + timedelta(days=ttl_days)
    for _ in range(5):
        short_code = secrets.token_urlsafe(9)  # 12 URL-safe chars (~72 bits entropy)
        try:
            row = await db.fetchrow(
                """
                INSERT INTO automation_tracked_links (
                    id, org_id, automation_id, execution_id, connected_account_id,
                    platform, step_id, short_code, destination_url, expires_at
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                ON CONFLICT (execution_id, step_id) DO UPDATE
                SET updated_at = NOW()
                RETURNING id, short_code, destination_url, first_clicked_at, click_count
                """,
                uuid4(),
                org_id,
                automation_id,
                execution_id,
                connected_account_id,
                platform,
                step_id,
                short_code,
                destination_url,
                expires_at,
            )
            if row is not None:
                return row
        except asyncpg.UniqueViolationError:
            continue
    raise RuntimeError("Could not allocate unique tracked short_code")


async def lookup_and_record_click(
    db: DBExecutor,
    *,
    short_code: str,
    is_bot: bool,
    now: datetime,
) -> str | None:
    """
    Look up destination_url for `short_code` and atomically record either a
    human click (`first_clicked_at`, `click_count`) or a crawler hit (`bot_hit_count`).
    """
    if is_bot:
        return await db.fetchval(
            """
            UPDATE automation_tracked_links
            SET bot_hit_count = bot_hit_count + 1
            WHERE short_code = $1
              AND (expires_at IS NULL OR expires_at > $2)
            RETURNING destination_url
            """,
            short_code,
            now,
        )

    return await db.fetchval(
        """
        UPDATE automation_tracked_links
        SET first_clicked_at = COALESCE(first_clicked_at, $2),
            last_clicked_at = $2,
            click_count = click_count + 1
        WHERE short_code = $1
          AND (expires_at IS NULL OR expires_at > $2)
        RETURNING destination_url
        """,
        short_code,
        now,
    )


async def was_link_clicked(
    db: DBExecutor,
    *,
    tracked_link_id: UUID,
    org_id: UUID,
) -> bool:
    """Authoritative PostgreSQL check used by `tracking.link_clicked` before Follow-up DM."""
    val = await db.fetchval(
        """
        SELECT first_clicked_at IS NOT NULL
        FROM automation_tracked_links
        WHERE id = $1
          AND org_id = $2
        """,
        tracked_link_id,
        org_id,
    )
    return bool(val)


async def get_tracked_link_by_id(
    db: DBExecutor,
    *,
    tracked_link_id: UUID,
    org_id: UUID,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT id, short_code, destination_url, first_clicked_at, click_count
        FROM automation_tracked_links
        WHERE id = $1
          AND org_id = $2
        """,
        tracked_link_id,
        org_id,
    )
