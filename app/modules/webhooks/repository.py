"""
Raw SQL for webhook_events and data_deletion_requests.

Tenant isolation: every query is scoped by an event, account or organization
ID EXCEPT ``find_active_account``. That one is the single deliberate
cross-tenant query: a webhook only names the platform account, and this
lookup is how we find which organization owns it. It only matches ACTIVE
accounts, so events for unknown or disconnected accounts are never stored.

JSON is passed as text and cast in SQL (and read back as text) so this works
whether or not your pool registers a JSON codec.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any
from uuid import UUID

import asyncpg

from app.core.database import DBExecutor

_FINAL_STATUSES = frozenset({"processed", "skipped", "failed", "dead"})


# -----------------------------------------------------------------------------
# Tenant lookup (the single deliberate cross-tenant query on webhook receive)
# -----------------------------------------------------------------------------
async def find_active_account(
    db: DBExecutor,
    *,
    platform: str,
    platform_account_id: str,
) -> asyncpg.Record | None:
    """
    Find an ACTIVE connected account by its external platform identity
    (e.g., Meta's `entry.id` string).

    WHY cross-tenant?
    Incoming webhooks from Meta only identify the Instagram account ID,
    never our internal org_id. Returning only status='active' rows ensures
    events for disconnected or unknown accounts are dropped immediately.
    """
    return await db.fetchrow(
        """
        SELECT id, org_id
        FROM connected_accounts
        WHERE platform = $1
          AND platform_account_id = $2
          AND status = 'active'
        """,
        platform,
        platform_account_id,
    )


# NEW IN PHASE 0: Clean internal-UUID active check for webhooks/processing.py
async def is_connected_account_active(
    db: DBExecutor,
    *,
    org_id: UUID,
    account_id: UUID,
) -> bool:
    """
    Verify that a connected account is STILL active right before processing
    a queued webhook event.

    WHY filter by BOTH id AND org_id?
    Defense-in-depth tenant isolation: every internal lookup after initial
    webhook tenant resolution must remain scoped to `org_id`.
    """
    val = await db.fetchval(
        """
        SELECT 1
        FROM connected_accounts
        WHERE id = $1
          AND org_id = $2
          AND status = 'active'
        """,
        account_id,
        org_id,
    )
    return val is not None


# -----------------------------------------------------------------------------
# Webhook Events
# -----------------------------------------------------------------------------
async def insert_event(
    db: DBExecutor,
    *,
    platform: str,
    org_id: UUID,
    connected_account_id: UUID,
    event_type: str,
    dedupe_key: str,
    payload: dict[str, Any],
) -> UUID | None:
    """Insert an event. Returns None when it is a duplicate delivery."""
    return await db.fetchval(
        """
        INSERT INTO webhook_events
            (platform, org_id, connected_account_id, event_type, dedupe_key, payload)
        VALUES ($1, $2, $3, $4, $5, $6::text::jsonb)
        ON CONFLICT (platform, dedupe_key) DO NOTHING
        RETURNING id
        """,
        platform,
        org_id,
        connected_account_id,
        event_type,
        dedupe_key,
        json.dumps(payload),
    )


async def claim_for_processing(
    db: DBExecutor,
    *,
    event_id: UUID,
    lease: timedelta,
) -> asyncpg.Record | None:
    """
    Atomically claim one webhook event for processing using an UPDATE lease.

    Returns None if the event is already finished or another worker holds
    a non-expired lease (prevents duplicate concurrent execution).
    """
    return await db.fetchrow(
        """
        UPDATE webhook_events
           SET status = 'processing',
               attempts = attempts + 1,
               locked_at = now(),
               updated_at = now()
         WHERE id = $1
           AND (
               status IN ('received', 'failed')
               OR (status = 'processing' AND locked_at < now() - $2::interval)
           )
        RETURNING id, org_id, connected_account_id, platform, event_type,
                  dedupe_key, attempts, payload::text AS payload
        """,
        event_id,
        lease,
    )


async def set_outcome(
    db: DBExecutor,
    event_id: UUID,
    status: str,
    error: str | None = None,
) -> None:
    """Record final/retryable processing outcome for a webhook event."""
    if status not in _FINAL_STATUSES:
        raise ValueError(f"Invalid outcome status: {status}")

    # FIXED IN PHASE 0: corrected column name `processed_at` (was `processsed_at`).
    await db.execute(
        """
        UPDATE webhook_events
           SET status = $2,
               last_error = LEFT($3, 500),
               locked_at = NULL,
               processed_at = CASE
                   WHEN $2 IN ('processed', 'skipped') THEN now()
                   ELSE processed_at
               END,
               updated_at = now()
         WHERE id = $1
        """,
        event_id,
        status,
        error,
    )


async def list_stale(
    db: DBExecutor,
    *,
    received_after: timedelta,
    failed_after: timedelta,
    max_attempts: int,
    limit: int,
) -> list[UUID]:
    """Find events that were never queued, or failed and missed their retry."""
    # FIXED IN PHASE 0: removed stray ')' after now() in the first WHERE clause.
    rows = await db.fetch(
        """
        SELECT id
        FROM webhook_events
        WHERE (status = 'received' AND received_at < now() - $1::interval)
           OR (status = 'failed' AND attempts < $3 AND updated_at < now() - $2::interval)
        ORDER BY received_at
        LIMIT $4
        """,
        received_after,
        failed_after,
        max_attempts,
        limit,
    )
    return [row["id"] for row in rows]


async def purge_old(db: DBExecutor, *, retention_days: int) -> int:
    """Delete finished events past PII retention window."""
    deleted_count = await db.fetchval(
        """
        WITH deleted AS (
            DELETE FROM webhook_events
             WHERE received_at < now() - make_interval(days => $1)
               AND status IN ('processed', 'skipped', 'dead')
            RETURNING 1
        )
        SELECT count(*) FROM deleted
        """,
        retention_days,
    )
    return int(deleted_count or 0)


async def delete_events_for_accounts(
    db: DBExecutor,
    account_ids: list[UUID],
) -> int:
    if not account_ids:
        return 0

    deleted_count = await db.fetchval(
        """
        WITH deleted AS (
            DELETE FROM webhook_events
             WHERE connected_account_id = ANY($1::uuid[])
            RETURNING 1
        )
        SELECT count(*) FROM deleted
        """,
        account_ids,
    )
    return int(deleted_count or 0)


# -----------------------------------------------------------------------------
# Meta Data Deletion Requests
# -----------------------------------------------------------------------------
async def create_deletion_request(
    db: DBExecutor,
    *,
    code: str,
    platform: str,
    external_user_id: str,
) -> None:
    await db.execute(
        """
        INSERT INTO data_deletion_requests (confirmation_code, platform, external_user_id)
        VALUES ($1, $2, $3)
        """,
        code,
        platform,
        external_user_id,
    )


async def finish_deletion_request(
    db: DBExecutor,
    *,
    code: str,
    status: str,
    accounts_affected: int = 0,
    error: str | None = None,
) -> None:
    await db.execute(
        """
        UPDATE data_deletion_requests
           SET status = $2,
               accounts_affected = $3,
               error = LEFT($4, 500),
               completed_at = now()
         WHERE confirmation_code = $1
        """,
        code,
        status,
        accounts_affected,
        error,
    )


async def get_deletion_request(
    db: DBExecutor,
    code: str,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT status, requested_at, completed_at
        FROM data_deletion_requests
        WHERE confirmation_code = $1
        """,
        code,
    )

# from __future__ import annotations

# import json
# from datetime import timedelta
# from typing import Any
# from uuid import UUID

# import asyncpg

# from app.core.database import DBExecutor

# _FINAL_STATUSES = frozenset({"processed", "skipped", "failed", "dead"})


# # Tenant lookup (the one cross-tenant query)
# async def find_active_account(
#     db: DBExecutor,
#     *,
#     platform: str,
#     platform_account_id: str,
# ) -> asyncpg.Record | None:
#     """Find an active connected account by its external platform identity."""
#     return await db.fetchrow(
#         """
#         SELECT id, org_id
#         FROM connected_accounts
#         WHERE platform = $1
#           AND platform_account_id = $2
#           AND status = 'active'
#         """,
#         platform,
#         platform_account_id,
#     )


# # Events
# # -------------------------------------------------------------------------------
# async def insert_event(
#     db: DBExecutor,
#     *,
#     platform: str,
#     org_id: UUID,
#     connected_account_id: UUID,
#     event_type: str,
#     dedupe_key: str,
#     payload: dict[str, Any],
# ) -> UUID | None:
#     """Insert an event. Returns None when it is a duplicate delivery."""
#     return await db.fetchval(
#         """
#         INSERT INTO webhook_events
#         (platform, org_id, connected_account_id, event_type, dedupe_key, payload)
#         VALUES ($1, $2, $3, $4, $5, $6::text::jsonb)
#         ON CONFLICT (platform, dedupe_key) DO NOTHING
#         RETURNING id
#         """,
#         platform,
#         org_id,
#         connected_account_id,
#         event_type,
#         dedupe_key,
#         json.dumps(payload),
#     )


# async def claim_for_processing(
#     db: DBExecutor,
#     *,
#     event_id: UUID,
#     lease: timedelta,
# ) -> asyncpg.Record | None:
#     """
#     Atomically take an event for processing.

#     Returns None if it is already finished, or another worker holds a fresh
#     lease. This is what makes duplicate task deliveries harmless.
#     """
#     return await db.fetchrow(
#         """
#         UPDATE webhook_events
#             SET status = 'processing',
#                 attempts = attempts + 1,
#                 locked_at = now(),
#                 updated_at = now()
#          WHERE id = $1
#             AND (status IN ('received', 'failed')
#                  OR (status = 'processing' AND locked_at < now() - $2::interval))
#         RETURNING id, org_id, connected_account_id, platform, event_type, 
#         dedupe_key, attempts, payload::text AS payload
#         """,
#         event_id,
#         lease,
#     )


# async def set_outcome(
#     db: DBExecutor,
#     event_id: UUID,
#     status: str,
#     error: str | None = None,
# ) -> None:
#     if status not in _FINAL_STATUSES:
#         raise ValueError(f"INvaild outcome status : {status}")
#     await db.execute(
#         """
#         UPDATE webhook_events
#             SET status = $2,
#                 last_error = LEFT($3, 500),
#                 locked_at = NULL,
#                 processsed_at = CASE WHEN $2 IN ('processed', 'skipped') THEN now() ELSE processed_at END,
#                 updated_at = now()
#             WHERE id = $1
#         """,
#         event_id,
#         status,
#         error,
#     )


# async def list_stale(
#     db: DBExecutor,
#     *,
#     received_after: timedelta,
#     failed_after: timedelta,
#     max_attempts: int,
#     limit: int,
# ) -> list[UUID]:
#     """Events that were never queued, or failed and lost their retry."""
#     rows = await db.fetch(
#         """
#         SELECT id FROM webhook_events
#          WHERE (status = 'received' AND received_at < now()) - $1::interval)
#             OR (status = 'failed' AND attempts < $3 AND updated_at < now() - $2::interval)
#         ORDER BY received_at
#         LIMIT $4
#         """,
#         received_after,
#         failed_after,
#         max_attempts,
#         limit,
#     )
#     return [row["id"] for row in rows]


# async def purge_old(db: DBExecutor, *, retention_days: int) -> int:
#     """Delete finished events past retention (they contain customer text)."""
#     deleted_count = await db.fetchval(
#         """
#         WITH deleted AS (
#             DELETE FROM webhook_events
#              WHERE received_at < now() - make_interval(days => $1)
#                AND status IN ('processed', 'skipped', 'dead')
#             RETURNING 1
#         )
#         SELECT count(*) FROM deleted
#         """,
#         retention_days,
#     )
#     return deleted_count or 0


# async def delete_events_for_accounts(
#     db: DBExecutor,
#     account_ids: list[UUID],
# ) -> int:
#     if not account_ids:
#         return 0

#     deleted_count = await db.fetchval(
#         """
#         WITH deleted AS (
#             DELETE FROM webhook_events
#              WHERE connected_account_id = ANY($1::uuid[])
#             RETURNING 1
#         )
#         SELECT count(*) FROM deleted
#         """,
#         account_ids,
#     )

#     return deleted_count or 0


# # Data deletion requests
# # --------------------------------------------------------------------------- #
# async def create_deletion_request(
#     db: DBExecutor, *, code: str, platform: str, external_user_id: str
# ) -> None:
#     await db.execute(
#         """
#         INSERT INTO data_deletion_requests (confirmation_code, platform, external_user_id)
#         VALUES ($1, $2, $3)
#         """,
#         code,
#         platform,
#         external_user_id,
#     )


# async def finish_deletion_request(
#     db: DBExecutor,
#     *,
#     code: str,
#     status: str,
#     accounts_affected: int = 0,
#     error: str | None = None,
# ) -> None:
#     await db.execute(
#         """
#         UPDATE data_deletion_requests
#            SET status = $2, accounts_affected = $3, error = LEFT($4, 500), completed_at = now()
#          WHERE confirmation_code = $1
#         """,
#         code,
#         status,
#         accounts_affected,
#         error,
#     )


# async def get_deletion_request(
#     db: DBExecutor,
#     code: str,
# ) -> asyncpg.Record | None:
#     return await db.fetchrow(
#         """
#         SELECT status, requested_at, completed_at
#           FROM data_deletion_requests
#          WHERE confirmation_code = $1
#         """,
#         code,
#     )
