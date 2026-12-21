"""
===============================================================================
LEARNING BLUEPRINT — PHASE 3, STEP 3
===============================================================================
WHERE TO ADD:
    app/modules/automations/repository.py

WHAT THIS CODE DOES:
    Parameterized raw SQL repository for the `automations` table:
      - `insert_automation`
      - `get_by_id` / `lock_by_id` (`FOR UPDATE`)
      - `list_by_org` (filtered & paginated)
      - `update_automation`
      - `set_status`
      - `soft_delete` (atomically archives + sets `deleted_at`)
      - `count_active_by_org_and_platform` (for atomic billing quota locking)
      - `list_active_for_account_and_trigger` (hot dispatch query ready for Phase 4!)

WHY IT EXISTS:
    1. Every single query filters by `org_id` and `deleted_at IS NULL` (except
       the hot dispatch query which filters by `connected_account_id`, already
       verified tenant-owned by the webhook worker).
    2. Parses ONLY the `config` JSONB column explicitly via `json.loads()`
       instead of using `core/mappers.py:record_to_dict()`, avoiding accidental
       coercion of string IDs or names!
===============================================================================
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import asyncpg

from app.core.database import DBExecutor
from app.modules.automations.schemas import AutomationResponse

_COLUMNS = """
    id,
    org_id,
    connected_account_id,
    platform,
    template_id,
    template_slug,
    template_version,
    schema_version,
    name,
    description,
    status,
    trigger_type,
    priority,
    stop_other_automations,
    config::text AS config,
    created_by_user_id,
    activated_at,
    paused_at,
    created_at,
    updated_at
"""


def _row_to_response(row: asyncpg.Record) -> AutomationResponse:
    data = dict(row)
    raw_config = data.get("config")
    if isinstance(raw_config, str):
        data["config"] = json.loads(raw_config)
    return AutomationResponse.model_validate(data)


async def insert_automation(
    db: DBExecutor,
    *,
    org_id: UUID,
    connected_account_id: UUID,
    platform: str,
    template_id: UUID,
    template_slug: str,
    template_version: int,
    schema_version: int,
    name: str,
    description: str,
    trigger_type: str,
    priority: int,
    stop_other_automations: bool,
    config: dict[str, Any],
    created_by_user_id: UUID | None,
) -> AutomationResponse:
    row = await db.fetchrow(
        f"""
        INSERT INTO automations (
            id, org_id, connected_account_id, platform,
            template_id, template_slug, template_version, schema_version,
            name, description, status, trigger_type,
            priority, stop_other_automations, config, created_by_user_id
        )
        VALUES (
            $1, $2, $3, $4,
            $5, $6, $7, $8,
            $9, $10, 'draft', $11,
            $12, $13, $14::text::jsonb, $15
        )
        RETURNING {_COLUMNS}
        """,
        uuid4(),
        org_id,
        connected_account_id,
        platform,
        template_id,
        template_slug,
        template_version,
        schema_version,
        name,
        description,
        trigger_type,
        priority,
        stop_other_automations,
        json.dumps(config),
        created_by_user_id,
    )
    if row is None:
        raise RuntimeError("Failed to insert automation")
    return _row_to_response(row)


async def get_by_id(
    db: DBExecutor,
    *,
    org_id: UUID,
    automation_id: UUID,
) -> AutomationResponse | None:
    row = await db.fetchrow(
        f"""
        SELECT {_COLUMNS}
        FROM automations
        WHERE id = $1
          AND org_id = $2
          AND deleted_at IS NULL
        """,
        automation_id,
        org_id,
    )
    return _row_to_response(row) if row is not None else None


async def lock_by_id(
    db: DBExecutor,
    *,
    org_id: UUID,
    automation_id: UUID,
) -> AutomationResponse | None:
    """Lock one automation row FOR UPDATE inside a transaction."""
    row = await db.fetchrow(
        f"""
        SELECT {_COLUMNS}
        FROM automations
        WHERE id = $1
          AND org_id = $2
          AND deleted_at IS NULL
        FOR UPDATE
        """,
        automation_id,
        org_id,
    )
    return _row_to_response(row) if row is not None else None


async def list_by_org(
    db: DBExecutor,
    *,
    org_id: UUID,
    platform: str | None = None,
    connected_account_id: UUID | None = None,
    status: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[AutomationResponse], int]:
    conditions = ["org_id = $1", "deleted_at IS NULL"]
    params: list[Any] = [org_id]

    if platform is not None:
        params.append(platform)
        conditions.append(f"platform = ${len(params)}")

    if connected_account_id is not None:
        params.append(connected_account_id)
        conditions.append(f"connected_account_id = ${len(params)}")

    if status is not None:
        params.append(status)
        conditions.append(f"status = ${len(params)}")

    where_sql = " AND ".join(conditions)

    total = await db.fetchval(
        f"SELECT COUNT(*) FROM automations WHERE {where_sql}",
        *params,
    )

    page_params = [*params, limit, offset]
    rows = await db.fetch(
        f"""
        SELECT {_COLUMNS}
        FROM automations
        WHERE {where_sql}
        ORDER BY created_at DESC
        LIMIT ${len(params) + 1}
        OFFSET ${len(params) + 2}
        """,
        *page_params,
    )
    return [_row_to_response(row) for row in rows], int(total or 0)


async def update_automation(
    db: DBExecutor,
    *,
    org_id: UUID,
    automation_id: UUID,
    name: str,
    description: str,
    priority: int,
    stop_other_automations: bool,
    config: dict[str, Any],
    schema_version: int,
) -> AutomationResponse | None:
    row = await db.fetchrow(
        f"""
        UPDATE automations
        SET name = $3,
            description = $4,
            priority = $5,
            stop_other_automations = $6,
            config = $7::text::jsonb,
            schema_version = $8
        WHERE id = $1
          AND org_id = $2
          AND deleted_at IS NULL
        RETURNING {_COLUMNS}
        """,
        automation_id,
        org_id,
        name,
        description,
        priority,
        stop_other_automations,
        json.dumps(config),
        schema_version,
    )
    return _row_to_response(row) if row is not None else None


async def set_status(
    db: DBExecutor,
    *,
    org_id: UUID,
    automation_id: UUID,
    status: str,
    activated_at: datetime | None = None,
    paused_at: datetime | None = None,
) -> AutomationResponse | None:
    row = await db.fetchrow(
        f"""
        UPDATE automations
        SET status = $3,
            activated_at = COALESCE($4, activated_at),
            paused_at = COALESCE($5, paused_at)
        WHERE id = $1
          AND org_id = $2
          AND deleted_at IS NULL
        RETURNING {_COLUMNS}
        """,
        automation_id,
        org_id,
        status,
        activated_at,
        paused_at,
    )
    return _row_to_response(row) if row is not None else None


async def soft_delete(
    db: DBExecutor,
    *,
    org_id: UUID,
    automation_id: UUID,
    now: datetime,
) -> bool:
    """
    Archive & soft-delete an automation.
    Setting status='archived' alongside deleted_at satisfies
    `ck_automations_deleted_not_active` and immediately releases quota!
    """
    result = await db.execute(
        """
        UPDATE automations
        SET status = 'archived',
            deleted_at = $3,
            paused_at = COALESCE(paused_at, $3)
        WHERE id = $1
          AND org_id = $2
          AND deleted_at IS NULL
        """,
        automation_id,
        org_id,
        now,
    )
    return result != "UPDATE 0"


async def count_active_by_org_and_platform(
    db: DBExecutor,
    *,
    org_id: UUID,
    platform: str,
) -> int:
    """
    Authoritative count of currently active automations for billing quota checks
    (`ig.automations_active`, future `wa.automations_active`, etc.).
    """
    val = await db.fetchval(
        """
        SELECT COUNT(*)
        FROM automations
        WHERE org_id = $1
          AND platform = $2
          AND status = 'active'
          AND deleted_at IS NULL
        """,
        org_id,
        platform,
    )
    return int(val or 0)


async def list_active_for_account_and_trigger(
    db: DBExecutor,
    *,
    org_id: UUID,
    connected_account_id: UUID,
    trigger_type: str,
) -> list[AutomationResponse]:
    """
    Hot dispatch query (uses partial index `idx_automations_active_dispatch`).
    Ready for Phase 4 execution engine!
    """
    rows = await db.fetch(
        f"""
        SELECT {_COLUMNS}
        FROM automations
        WHERE org_id = $1
          AND connected_account_id = $2
          AND trigger_type = $3
          AND status = 'active'
          AND deleted_at IS NULL
        ORDER BY priority DESC, created_at ASC
        """,
        org_id,
        connected_account_id,
        trigger_type,
    )
    return [_row_to_response(row) for row in rows]
