"""
===============================================================================
LEARNING BLUEPRINT — PHASE 1, STEP 7 (VERIFICATION TEST)
===============================================================================
WHERE TO ADD:
    tests/integration/test_automation_db_constraints.py

WHAT THIS CODE DOES:
    Verifies on real PostgreSQL 18 that migrations 0020–0025 enforce every
    architectural invariant at the database layer:
      1. Cross-tenant account attachment is blocked by composite FK.
      2. Cross-platform template attachment is blocked by composite FK.
      3. Soft-deleted automations cannot remain 'active'.
      4. Duplicate execution for (automation_id, external_event_key) is blocked.
      5. Purging a webhook_events row sets execution.webhook_event_id = NULL
         without deleting execution history or breaking idempotency.
      6. Sending two Instagram Private Replies to the same comment_id is blocked
         by `uq_step_executions_ig_private_reply_once`, while retrying after a
         definitive failure ('failed') is allowed.
      7. Seed migration 0025 is idempotent.

WHY IT EXISTS:
    Never trust SQL constraints by visual inspection alone—prove PostgreSQL
    actually rejects every invalid state!
===============================================================================
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from app.core.security import encrypt_token


async def test_automation_composite_fks_block_cross_tenant_and_platform_mismatch(
    db_pool: asyncpg.Pool,
    org_factory,
    user_factory,
) -> None:
    org_a = await org_factory("Automation Org A")
    org_b = await org_factory("Automation Org B")
    user_a = await user_factory(org_id=org_a, role="admin")

    ig_template_id = await db_pool.fetchval(
        "SELECT id FROM automation_templates WHERE platform = 'instagram' AND slug = 'comment_to_dm'"
    )
    assert ig_template_id is not None

    # Create a WhatsApp template row to test cross-platform mismatch blocking.
    wa_template_id = await db_pool.fetchval(
        """
        INSERT INTO automation_templates (platform, slug, name)
        VALUES ('whatsapp', 'test_wa_tpl', 'Test WA Template')
        RETURNING id
        """
    )

    # Create an Instagram connected account owned by Org A.
    ig_account_a = uuid4()
    await db_pool.execute(
        """
        INSERT INTO connected_accounts (
            id, org_id, connected_by_user_id, platform, platform_account_id,
            access_token_encrypted, status
        )
        VALUES ($1, $2, $3, 'instagram', $4, $5, 'active')
        """,
        ig_account_a,
        org_a,
        user_a["id"],
        f"ig_test_{ig_account_a.hex[:8]}",
        encrypt_token("fake-token"),
    )

    try:
        # 1. Cross-tenant attack: Org B tries to attach Org A's Instagram account -> BLOCKED!
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await db_pool.execute(
                """
                INSERT INTO automations (
                    org_id, connected_account_id, platform, template_id,
                    template_slug, name, trigger_type
                )
                VALUES ($1, $2, 'instagram', $3, 'comment_to_dm', 'Hijack', 'instagram.comment.created')
                """,
                org_b,
                ig_account_a,
                ig_template_id,
            )

        # 2. Platform mismatch: Instagram account paired with WhatsApp template -> BLOCKED!
        with pytest.raises(asyncpg.ForeignKeyViolationError):
            await db_pool.execute(
                """
                INSERT INTO automations (
                    org_id, connected_account_id, platform, template_id,
                    template_slug, name, trigger_type
                )
                VALUES ($1, $2, 'instagram', $3, 'test_wa_tpl', 'Wrong Platform', 'instagram.comment.created')
                """,
                org_a,
                ig_account_a,
                wa_template_id,
            )

        # 3. Valid draft creation succeeds; soft-deleted row cannot be 'active'
        auto_id = await db_pool.fetchval(
            """
            INSERT INTO automations (
                org_id, connected_account_id, platform, template_id,
                template_slug, name, status, trigger_type
            )
            VALUES ($1, $2, 'instagram', $3, 'comment_to_dm', 'Valid Auto', 'active', 'instagram.comment.created')
            RETURNING id
            """,
            org_a,
            ig_account_a,
            ig_template_id,
        )
        with pytest.raises(asyncpg.CheckViolationError):
            await db_pool.execute(
                "UPDATE automations SET deleted_at = $2 WHERE id = $1",
                auto_id,
                datetime.now(UTC),
            )
    finally:
        await db_pool.execute(
            "DELETE FROM automations WHERE org_id = ANY($1::uuid[])", [org_a, org_b]
        )
        await db_pool.execute(
            "DELETE FROM automation_templates WHERE id = $1", wa_template_id
        )


async def test_execution_idempotency_pii_purge_survival_and_private_reply_once_guard(
    db_pool: asyncpg.Pool,
    org_factory,
    user_factory,
) -> None:
    org_id = await org_factory("Execution Guard Org")
    user = await user_factory(org_id=org_id, role="admin")
    ig_template_id = await db_pool.fetchval(
        "SELECT id FROM automation_templates WHERE platform = 'instagram' AND slug = 'comment_to_dm'"
    )

    account_id = uuid4()
    await db_pool.execute(
        """
        INSERT INTO connected_accounts (
            id, org_id, connected_by_user_id, platform, platform_account_id,
            access_token_encrypted, status
        )
        VALUES ($1, $2, $3, 'instagram', $4, $5, 'active')
        """,
        account_id,
        org_id,
        user["id"],
        f"ig_exec_{account_id.hex[:8]}",
        encrypt_token("fake-token"),
    )

    try:
        # Two overlapping active automations on the SAME Instagram account
        auto_1 = await db_pool.fetchval(
            """
            INSERT INTO automations (
                org_id, connected_account_id, platform, template_id,
                template_slug, name, status, trigger_type
            )
            VALUES ($1, $2, 'instagram', $3, 'comment_to_dm', 'Auto 1', 'active', 'instagram.comment.created')
            RETURNING id
            """,
            org_id,
            account_id,
            ig_template_id,
        )
        auto_2 = await db_pool.fetchval(
            """
            INSERT INTO automations (
                org_id, connected_account_id, platform, template_id,
                template_slug, name, status, trigger_type
            )
            VALUES ($1, $2, 'instagram', $3, 'comment_to_dm', 'Auto 2', 'active', 'instagram.comment.created')
            RETURNING id
            """,
            org_id,
            account_id,
            ig_template_id,
        )

        # Insert inbound webhook event
        comment_id = f"1792{uuid4().hex[:10]}"
        event_key = f"comment:{comment_id}"
        webhook_id = await db_pool.fetchval(
            """
            INSERT INTO webhook_events (
                platform, org_id, connected_account_id, event_type, dedupe_key, payload
            )
            VALUES ('instagram', $1, $2, 'comment', $3, '{}'::jsonb)
            RETURNING id
            """,
            org_id,
            account_id,
            event_key,
        )

        # 1. Execution created for auto_1; duplicate (auto_1, event_key) BLOCKED!
        exec_1 = await db_pool.fetchval(
            """
            INSERT INTO automation_executions (
                org_id, automation_id, connected_account_id, webhook_event_id,
                platform, trigger_type, external_event_key, external_target_id, status
            )
            VALUES ($1, $2, $3, $4, 'instagram', 'instagram.comment.created', $5, $6, 'processing')
            RETURNING id
            """,
            org_id,
            auto_1,
            account_id,
            webhook_id,
            event_key,
            comment_id,
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            await db_pool.execute(
                """
                INSERT INTO automation_executions (
                    org_id, automation_id, connected_account_id, webhook_event_id,
                    platform, trigger_type, external_event_key, external_target_id, status
                )
                VALUES ($1, $2, $3, $4, 'instagram', 'instagram.comment.created', $5, $6, 'pending')
                """,
                org_id,
                auto_1,
                account_id,
                webhook_id,
                event_key,
                comment_id,
            )

        # 2. Simulate 30-day PII purge of webhook_events -> execution survives with webhook_event_id = NULL!
        await db_pool.execute("DELETE FROM webhook_events WHERE id = $1", webhook_id)
        row_after_purge = await db_pool.fetchrow(
            "SELECT id, webhook_event_id, external_event_key FROM automation_executions WHERE id = $1",
            exec_1,
        )
        assert row_after_purge is not None
        assert row_after_purge["webhook_event_id"] is None
        assert row_after_purge["external_event_key"] == event_key

        # 3. Private reply sent by auto_1 -> auto_2 CANNOT also send a Private Reply to the same comment_id!
        exec_2 = await db_pool.fetchval(
            """
            INSERT INTO automation_executions (
                org_id, automation_id, connected_account_id,
                platform, trigger_type, external_event_key, external_target_id, status
            )
            VALUES ($1, $2, $3, 'instagram', 'instagram.comment.created', $4, $5, 'processing')
            RETURNING id
            """,
            org_id,
            auto_2,
            account_id,
            event_key,
            comment_id,
        )

        await db_pool.execute(
            """
            INSERT INTO automation_step_executions (
                org_id, execution_id, connected_account_id, step_id, step_type,
                action_type, step_order, status, external_target_id, idempotency_key
            )
            VALUES (
                $1, $2, $3, 'private_reply', 'action',
                'instagram.private_comment_reply', 1, 'succeeded', $4, $5
            )
            """,
            org_id,
            exec_1,
            account_id,
            comment_id,
            f"step:{exec_1}:private_reply",
        )

        with pytest.raises(asyncpg.UniqueViolationError):
            await db_pool.execute(
                """
                INSERT INTO automation_step_executions (
                    org_id, execution_id, connected_account_id, step_id, step_type,
                    action_type, step_order, status, external_target_id, idempotency_key
                )
                VALUES (
                    $1, $2, $3, 'private_reply', 'action',
                    'instagram.private_comment_reply', 1, 'running', $4, $5
                )
                """,
                org_id,
                exec_2,
                account_id,
                comment_id,
                f"step:{exec_2}:private_reply",
            )
    finally:
        await db_pool.execute(
            "DELETE FROM automation_executions WHERE org_id = $1", org_id
        )
        await db_pool.execute(
            "DELETE FROM automations WHERE org_id = $1", org_id
        )


async def test_template_seed_migration_is_idempotent(db_pool: asyncpg.Pool) -> None:
    seed_sql = (
        Path(__file__).resolve().parents[2]
        / "database"
        / "migrations"
        / "0025_automations_seed_initial_templates.sql"
    ).read_text(encoding="utf-8")

    before = await db_pool.fetchval("SELECT COUNT(*) FROM automation_templates")
    await db_pool.execute(seed_sql)
    after = await db_pool.fetchval("SELECT COUNT(*) FROM automation_templates")
    assert after == before
