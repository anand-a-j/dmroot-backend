"""
===============================================================================
LEARNING BLUEPRINT — PHASE 2, STEP 10
===============================================================================
WHERE TO ADD:
    app/modules/automations/template_repository.py

WHAT THIS CODE DOES:
    Parameterized raw SQL queries for reading `automation_templates` from
    PostgreSQL.

WHY IT EXISTS:
    Keeps all template SQL isolated from services and parses JSONB explicitly
    without `record_to_dict()`.
===============================================================================
"""

from __future__ import annotations

from uuid import UUID

import asyncpg

from app.core.database import DBExecutor


async def list_enabled_templates(
    db: DBExecutor,
    *,
    platform: str | None = None,
) -> list[asyncpg.Record]:
    """List enabled template catalog rows ordered for workspace display."""
    if platform is not None:
        return await db.fetch(
            """
            SELECT
                id, platform, slug, name, description, category, icon,
                version, schema_version, is_enabled, sort_order,
                created_at, updated_at
            FROM automation_templates
            WHERE is_enabled = TRUE
              AND platform = $1
            ORDER BY sort_order ASC, name ASC
            """,
            platform,
        )

    return await db.fetch(
        """
        SELECT
            id, platform, slug, name, description, category, icon,
            version, schema_version, is_enabled, sort_order,
            created_at, updated_at
        FROM automation_templates
        WHERE is_enabled = TRUE
        ORDER BY platform ASC, sort_order ASC, name ASC
        """
    )


async def get_template_by_id(
    db: DBExecutor,
    template_id: UUID,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT
            id, platform, slug, name, description, category, icon,
            version, schema_version, is_enabled, sort_order,
            created_at, updated_at
        FROM automation_templates
        WHERE id = $1
        """,
        template_id,
    )


async def get_template_by_platform_and_slug(
    db: DBExecutor,
    *,
    platform: str,
    slug: str,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        """
        SELECT
            id, platform, slug, name, description, category, icon,
            version, schema_version, is_enabled, sort_order,
            created_at, updated_at
        FROM automation_templates
        WHERE platform = $1
          AND slug = $2
        """,
        platform,
        slug,
    )
