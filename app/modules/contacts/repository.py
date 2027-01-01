"""Parameterized raw SQL repository for multi-platform `contacts` and `contact_captures`."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from app.core.database import DBExecutor
from app.modules.contacts.schemas import CapturedLeadResponse, ContactResponse

_CONTACT_COLUMNS = """
    id, org_id, connected_account_id, platform, external_user_id,
    username, display_name, email, email_captured_at,
    is_following, follow_checked_at, last_interacted_at,
    opted_out, created_at, updated_at
"""


async def upsert_contact(
    db: DBExecutor,
    *,
    org_id: UUID,
    connected_account_id: UUID,
    platform: str,
    external_user_id: str,
    username: str | None = None,
    display_name: str | None = None,
    last_interacted_at: datetime | None = None,
) -> ContactResponse:
    """Create or update a platform contact idempotently (strictly org-scoped)."""
    row = await db.fetchrow(
        f"""
        INSERT INTO contacts (
            id, org_id, connected_account_id, platform, external_user_id,
            username, display_name, last_interacted_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
        ON CONFLICT (org_id, connected_account_id, external_user_id) DO UPDATE
        SET username = COALESCE(EXCLUDED.username, contacts.username),
            display_name = COALESCE(EXCLUDED.display_name, contacts.display_name),
            last_interacted_at = GREATEST(
                COALESCE(contacts.last_interacted_at, EXCLUDED.last_interacted_at),
                COALESCE(EXCLUDED.last_interacted_at, contacts.last_interacted_at)
            )
        RETURNING {_CONTACT_COLUMNS}
        """,
        uuid4(),
        org_id,
        connected_account_id,
        platform,
        external_user_id,
        username,
        display_name,
        last_interacted_at,
    )
    assert row is not None
    return ContactResponse.model_validate(dict(row))


async def update_contact_follow_status(
    db: DBExecutor,
    *,
    org_id: UUID,
    connected_account_id: UUID,
    external_user_id: str,
    is_following: bool | None,
    username: str | None = None,
    display_name: str | None = None,
    checked_at: datetime,
) -> None:
    """Persist officially verified follow status from Meta User Profile API."""
    await db.execute(
        """
        UPDATE contacts
        SET is_following = COALESCE($4, is_following),
            follow_checked_at = $5,
            username = COALESCE($6, username),
            display_name = COALESCE($7, display_name)
        WHERE org_id = $1
          AND connected_account_id = $2
          AND external_user_id = $3
        """,
        org_id,
        connected_account_id,
        external_user_id,
        is_following,
        checked_at,
        username,
        display_name,
    )


async def save_contact_email_capture(
    db: DBExecutor,
    *,
    org_id: UUID,
    contact_id: UUID,
    automation_id: UUID,
    execution_id: UUID,
    connected_account_id: UUID,
    platform: str,
    email: str,
    captured_at: datetime,
) -> UUID | None:
    """
    Save validated lowercase email on BOTH `contacts` AND `contact_captures`.
    Idempotent on `(execution_id, 'email')`.
    """
    normalized = email.strip().lower()
    await db.execute(
        """
        UPDATE contacts
        SET email = $3,
            email_captured_at = $4
        WHERE id = $1
          AND org_id = $2
        """,
        contact_id,
        org_id,
        normalized,
        captured_at,
    )
    return await db.fetchval(
        """
        INSERT INTO contact_captures (
            id, org_id, contact_id, automation_id, execution_id,
            connected_account_id, platform, field_name, field_value
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, 'email', $8)
        ON CONFLICT (execution_id, field_name) DO UPDATE
        SET field_value = EXCLUDED.field_value
        RETURNING id
        """,
        uuid4(),
        org_id,
        contact_id,
        automation_id,
        execution_id,
        connected_account_id,
        platform,
        normalized,
    )


async def mark_contact_opted_out(
    db: DBExecutor,
    *,
    org_id: UUID,
    connected_account_id: UUID,
    external_user_id: str,
    now: datetime,
) -> None:
    await db.execute(
        """
        UPDATE contacts
        SET opted_out = TRUE,
            opted_out_at = COALESCE(opted_out_at, $4)
        WHERE org_id = $1
          AND connected_account_id = $2
          AND external_user_id = $3
        """,
        org_id,
        connected_account_id,
        external_user_id,
        now,
    )


async def is_contact_opted_out(
    db: DBExecutor,
    *,
    org_id: UUID,
    connected_account_id: UUID,
    external_user_id: str,
) -> bool:
    val = await db.fetchval(
        """
        SELECT opted_out
        FROM contacts
        WHERE org_id = $1
          AND connected_account_id = $2
          AND external_user_id = $3
        """,
        org_id,
        connected_account_id,
        external_user_id,
    )
    return bool(val)


async def list_contacts_by_org(
    db: DBExecutor,
    *,
    org_id: UUID,
    platform: str | None = None,
    connected_account_id: UUID | None = None,
    has_email: bool | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[ContactResponse], int]:
    conditions = ["org_id = $1"]
    params: list[Any] = [org_id]

    if platform is not None:
        params.append(platform)
        conditions.append(f"platform = ${len(params)}")
    if connected_account_id is not None:
        params.append(connected_account_id)
        conditions.append(f"connected_account_id = ${len(params)}")
    if has_email is True:
        conditions.append("email IS NOT NULL")
    elif has_email is False:
        conditions.append("email IS NULL")

    where_sql = " AND ".join(conditions)
    total = await db.fetchval(
        f"SELECT COUNT(*) FROM contacts WHERE {where_sql}",
        *params,
    )
    rows = await db.fetch(
        f"""
        SELECT {_CONTACT_COLUMNS}
        FROM contacts
        WHERE {where_sql}
        ORDER BY updated_at DESC
        LIMIT ${len(params) + 1}
        OFFSET ${len(params) + 2}
        """,
        *params,
        limit,
        offset,
    )
    return [ContactResponse.model_validate(dict(r)) for r in rows], int(total or 0)


async def list_leads_by_automation(
    db: DBExecutor,
    *,
    org_id: UUID,
    automation_id: UUID,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[CapturedLeadResponse], int]:
    total = await db.fetchval(
        """
        SELECT COUNT(*)
        FROM contact_captures
        WHERE org_id = $1
          AND automation_id = $2
        """,
        org_id,
        automation_id,
    )
    rows = await db.fetch(
        """
        SELECT
            cc.id,
            cc.contact_id,
            cc.automation_id,
            cc.execution_id,
            cc.platform,
            c.external_user_id,
            c.username,
            cc.field_name,
            cc.field_value,
            cc.created_at
        FROM contact_captures cc
        JOIN contacts c ON c.id = cc.contact_id AND c.org_id = cc.org_id
        WHERE cc.org_id = $1
          AND cc.automation_id = $2
        ORDER BY cc.created_at DESC
        LIMIT $3
        OFFSET $4
        """,
        org_id,
        automation_id,
        limit,
        offset,
    )
    return [CapturedLeadResponse.model_validate(dict(r)) for r in rows], int(total or 0)


async def delete_contacts_for_accounts(
    db: DBExecutor,
    *,
    account_ids: list[UUID],
) -> int:
    """Meta Data Deletion compliance: deletes contacts & cascades contact_captures."""
    if not account_ids:
        return 0
    count = await db.fetchval(
        """
        WITH deleted AS (
            DELETE FROM contacts
            WHERE connected_account_id = ANY($1::uuid[])
            RETURNING 1
        )
        SELECT COUNT(*) FROM deleted
        """,
        account_ids,
    )
    return int(count or 0)
