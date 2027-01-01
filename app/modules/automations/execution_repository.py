# WHAT THIS CODE DOES:
#     Parameterized raw SQL repository for `automation_executions` and
#     `automation_step_executions`:
#       - Idempotent execution creation (`ON CONFLICT (automation_id, external_event_key) DO NOTHING`)
#       - Atomic execution claiming & state updates
#       - Idempotent step creation & Meta 1-private-reply-per-comment conflict handling
#       - Per-user-per-media public reply frequency counting
#       - Customer execution history, step drill-down, and analytics aggregation
#       - Stale execution discovery for worker crash recovery

# WHY IT EXISTS:
#     Keeps all execution & step ledger SQL isolated, parameterized, tenant-scoped,
#     and cleanly separated from business logic.


from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import asyncpg

from app.core.database import DBExecutor
from app.modules.automations.execution_schemas import (
    AutomationAnalyticsResponse,
    ExecutionSummaryResponse,
    StepExecutionResponse,
)


_EXEC_COLUMNS = """
    id,
    org_id,
    automation_id,
    connected_account_id,
    webhook_event_id,
    platform,
    trigger_type,
    external_event_key,
    external_actor_id,
    external_target_id,
    status,
    config_snapshot_version,
    current_step_id,
    waiting_reason,
    resume_at,
    state_data::text AS state_data,
    last_user_interaction_at,
    error_code,
    error_message,
    correlation_id,
    attempt_count,
    started_at,
    completed_at,
    created_at,
    updated_at
"""

_STEP_COLUMNS = """
    id,
    org_id,
    execution_id,
    connected_account_id,
    step_id,
    step_type,
    action_type,
    step_order,
    status,
    external_target_id,
    idempotency_key,
    usage_reservation_id,
    provider_reference_id,
    retry_count,
    error_code,
    error_message,
    result_metadata::text AS result_metadata,
    started_at,
    completed_at,
    created_at,
    updated_at
"""


def _row_to_execution_summary(row: asyncpg.Record) -> ExecutionSummaryResponse:
    data = dict(row)
    started = data.get("started_at")
    completed = data.get("completed_at")
    duration_ms: int | None = None
    if started is not None and completed is not None:
        duration_ms = max(0, int((completed - started).total_seconds() * 1000))
    data["duration_ms"] = duration_ms
    return ExecutionSummaryResponse.model_validate(data)


def _row_to_step_response(row: asyncpg.Record) -> StepExecutionResponse:
    data = dict(row)
    raw_meta = data.get("result_metadata")
    if isinstance(raw_meta, str):
        data["result_metadata"] = json.loads(raw_meta)
    return StepExecutionResponse.model_validate(data)



# -----------------------------------------------------------------------------
# Execution Creation & Lifecycle
# -----------------------------------------------------------------------------

async def create_execution_idempotent(
    db: DBExecutor,
    *,
    org_id: UUID,
    automation_id: UUID,
    connected_account_id: UUID,
    webhook_event_id: UUID | None,
    platform: str,
    trigger_type: str,
    external_event_key: str,
    external_actor_id: str | None,
    external_target_id: str | None,
    config_snapshot_version: int,
    correlation_id: str | None,
) -> UUID | None:
    """
    Create a pending execution row.
    Returns None if `(automation_id, external_event_key)` already exists (duplicate!).
    """
    return await db.fetchval(
        """
        INSERT INTO automation_executions (
            id, org_id, automation_id, connected_account_id, webhook_event_id,
            platform, trigger_type, external_event_key, external_actor_id,
            external_target_id, status, config_snapshot_version, correlation_id
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 'pending', $11, $12)
        ON CONFLICT (automation_id, external_event_key) DO NOTHING
        RETURNING id
        """,
        uuid4(),
        org_id,
        automation_id,
        connected_account_id,
        webhook_event_id,
        platform,
        trigger_type,
        external_event_key,
        external_actor_id,
        external_target_id,
        config_snapshot_version,
        correlation_id,
    )


async def claim_execution_for_run(
    db: DBExecutor,
    *,
    execution_id: UUID,
    now: datetime,
) -> asyncpg.Record | None:
    """
    Atomically transition an execution to 'processing' and bump attempt_count.
    Returns None if execution is already in a terminal state (succeeded, failed, etc.).
    """
    return await db.fetchrow(
        f"""
        UPDATE automation_executions
        SET status = 'processing',
            attempt_count = attempt_count + 1,
            started_at = COALESCE(started_at, $2),
            waiting_reason = NULL,
            resume_at = NULL
        WHERE id = $1
          AND status IN ('pending', 'processing', 'waiting')
        RETURNING {_EXEC_COLUMNS}
        """,
        execution_id,
        now,
    )


async def get_webhook_event_payload(
    db: DBExecutor,
    *,
    webhook_event_id: UUID,
) -> asyncpg.Record | None:
    """Load the original stored webhook row so the Celery worker can reconstruct InboundEvent."""
    return await db.fetchrow(
        """
        SELECT id, org_id, connected_account_id, platform, event_type,
               dedupe_key, payload::text AS payload
        FROM webhook_events
        WHERE id = $1
        """,
        webhook_event_id,
    )


async def update_execution_outcome(
    db: DBExecutor,
    *,
    execution_id: UUID,
    status: str,
    current_step_id: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    waiting_reason: str | None = None,
    resume_at: datetime | None = None,
    completed_at: datetime | None = None,
) -> None:
    await db.execute(
        """
        UPDATE automation_executions
        SET status = $2,
            current_step_id = COALESCE($3, current_step_id),
            error_code = $4,
            error_message = LEFT($5, 500),
            waiting_reason = $6,
            resume_at = $7,
            completed_at = COALESCE($8, completed_at)
        WHERE id = $1
        """,
        execution_id,
        status,
        current_step_id,
        error_code,
        error_message,
        waiting_reason,
        resume_at,
        completed_at,
    )


# -----------------------------------------------------------------------------
# Step Execution Ledger
# -----------------------------------------------------------------------------

async def get_step_by_execution_and_step_id(
    db: DBExecutor,
    *,
    execution_id: UUID,
    step_id: str,
) -> asyncpg.Record | None:
    return await db.fetchrow(
        f"""
        SELECT {_STEP_COLUMNS}
        FROM automation_step_executions
        WHERE execution_id = $1
          AND step_id = $2
        """,
        execution_id,
        step_id,
    )


async def start_or_retry_step(
    db: DBExecutor,
    *,
    org_id: UUID,
    execution_id: UUID,
    connected_account_id: UUID,
    step_id: str,
    step_type: str,
    action_type: str | None,
    step_order: int,
    external_target_id: str | None,
    idempotency_key: str,
    now: datetime,
) -> asyncpg.Record:
    """
    Insert a new 'running' step row OR bump retry_count on an existing retryable row.

    NOTE: If `action_type == 'instagram.private_comment_reply'` and ANOTHER
    automation already sent/is sending a Private Reply to the same `external_target_id`,
    PostgreSQL's partial unique index `uq_step_executions_ig_private_reply_once`
    raises `asyncpg.UniqueViolationError`, which the executor catches cleanly!
    """
    existing = await get_step_by_execution_and_step_id(
        db,
        execution_id=execution_id,
        step_id=step_id,
    )
    if existing is not None:
        row = await db.fetchrow(
            f"""
            UPDATE automation_step_executions
            SET status = 'running',
                retry_count = retry_count + 1,
                started_at = COALESCE(started_at, $2)
            WHERE id = $1
            RETURNING {_STEP_COLUMNS}
            """,
            existing["id"],
            now,
        )
        assert row is not None
        return row

    row = await db.fetchrow(
        f"""
        INSERT INTO automation_step_executions (
            id, org_id, execution_id, connected_account_id,
            step_id, step_type, action_type, step_order, status,
            external_target_id, idempotency_key, started_at
        )
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, 'running', $9, $10, $11)
        RETURNING {_STEP_COLUMNS}
        """,
        uuid4(),
        org_id,
        execution_id,
        connected_account_id,
        step_id,
        step_type,
        action_type,
        step_order,
        external_target_id,
        idempotency_key,
        now,
    )
    assert row is not None
    return row


async def record_skipped_step(
    db: DBExecutor,
    *,
    org_id: UUID,
    execution_id: UUID,
    connected_account_id: UUID,
    step_id: str,
    step_type: str,
    action_type: str | None,
    step_order: int,
    external_target_id: str | None,
    idempotency_key: str,
    reason_code: str,
    reason_message: str,
    metadata: dict[str, Any] | None,
    now: datetime,
) -> None:
    """Persist a skipped step (used when a condition is false or Private Reply already sent)."""
    await db.execute(
        """
        INSERT INTO automation_step_executions (
            id, org_id, execution_id, connected_account_id,
            step_id, step_type, action_type, step_order, status,
            external_target_id, idempotency_key, error_code, error_message,
            result_metadata, started_at, completed_at
        )
        VALUES (
            $1, $2, $3, $4,
            $5, $6, $7, $8, 'skipped',
            $9, $10, $11, LEFT($12, 500),
            $13::text::jsonb, $14, $14
        )
        ON CONFLICT (execution_id, step_id) DO UPDATE
        SET status = 'skipped',
            error_code = EXCLUDED.error_code,
            error_message = EXCLUDED.error_message,
            result_metadata = EXCLUDED.result_metadata,
            completed_at = EXCLUDED.completed_at
        """,
        uuid4(),
        org_id,
        execution_id,
        connected_account_id,
        step_id,
        step_type,
        action_type,
        step_order,
        external_target_id,
        idempotency_key,
        reason_code,
        reason_message,
        json.dumps(metadata or {}),
        now,
    )


async def finish_step(
    db: DBExecutor,
    *,
    step_row_id: UUID,
    status: str,
    provider_reference_id: str | None = None,
    usage_reservation_id: UUID | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    result_metadata: dict[str, Any] | None = None,
    completed_at: datetime | None = None,
) -> None:
    await db.execute(
        """
        UPDATE automation_step_executions
        SET status = $2,
            provider_reference_id = COALESCE($3, provider_reference_id),
            usage_reservation_id = COALESCE($4, usage_reservation_id),
            error_code = $5,
            error_message = LEFT($6, 500),
            result_metadata = $7::text::jsonb,
            completed_at = COALESCE($8, completed_at)
        WHERE id = $1
        """,
        step_row_id,
        status,
        provider_reference_id,
        usage_reservation_id,
        error_code,
        error_message,
        json.dumps(result_metadata or {}),
        completed_at,
    )


async def count_public_replies_for_actor_on_media(
    db: DBExecutor,
    *,
    org_id: UUID,
    connected_account_id: UUID,
    external_actor_id: str,
    media_id: str,
) -> int:
    """
    Count how many successful public comment replies we already posted to
    `external_actor_id` on `media_id` (enforces `max_replies_per_user_per_media`).
    """
    val = await db.fetchval(
        """
        SELECT COUNT(*)
        FROM automation_step_executions s
        JOIN automation_executions e ON e.id = s.execution_id
        WHERE s.org_id = $1
          AND s.connected_account_id = $2
          AND s.action_type = 'instagram.public_comment_reply'
          AND s.status = 'succeeded'
          AND e.external_actor_id = $3
          AND s.result_metadata->>'media_id' = $4
        """,
        org_id,
        connected_account_id,
        external_actor_id,
        media_id,
    )
    return int(val or 0)


# -----------------------------------------------------------------------------
# Customer Execution History & Analytics Queries (Strictly Org-Scoped)
# -----------------------------------------------------------------------------

async def list_executions_by_automation(
    db: DBExecutor,
    *,
    org_id: UUID,
    automation_id: UUID,
    status: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[ExecutionSummaryResponse], int]:
    conditions = ["org_id = $1", "automation_id = $2"]
    params: list[Any] = [org_id, automation_id]
    if status is not None:
        params.append(status)
        conditions.append(f"status = ${len(params)}")

    where_sql = " AND ".join(conditions)
    total = await db.fetchval(
        f"SELECT COUNT(*) FROM automation_executions WHERE {where_sql}",
        *params,
    )

    rows = await db.fetch(
        f"""
        SELECT {_EXEC_COLUMNS}
        FROM automation_executions
        WHERE {where_sql}
        ORDER BY created_at DESC
        LIMIT ${len(params) + 1}
        OFFSET ${len(params) + 2}
        """,
        *params,
        limit,
        offset,
    )
    return [_row_to_execution_summary(r) for r in rows], int(total or 0) 


async def get_execution_by_id(
    db: DBExecutor,
    *,
    org_id: UUID,
    automation_id: UUID,
    execution_id: UUID,
) -> ExecutionSummaryResponse | None:
    row = await db.fetchrow(
        f"""
        SELECT {_EXEC_COLUMNS}
        FROM automation_executions
        WHERE id = $1
          AND org_id = $2
          AND automation_id = $3
        """,
        execution_id,
        org_id,
        automation_id,
    )
    return _row_to_execution_summary(row) if row is not None else None



async def list_steps_for_execution(
    db: DBExecutor,
    *,
    org_id: UUID,
    execution_id: UUID,
) -> list[StepExecutionResponse]:
    rows = await db.fetch(
        f"""
        SELECT {_STEP_COLUMNS}
        FROM automation_step_executions
        WHERE org_id = $1
          AND execution_id = $2
        ORDER BY step_order ASC, created_at ASC
        """,
        org_id,
        execution_id,
    )
    return [_row_to_step_response(r) for r in rows]



async def get_analytics_by_automation(
    db: DBExecutor,
    *,
    org_id: UUID,
    automation_id: UUID,
) -> AutomationAnalyticsResponse:
    rows = await db.fetch(
        """
        SELECT status, COUNT(*) AS cnt
        FROM automation_executions
        WHERE org_id = $1
          AND automation_id = $2
        GROUP BY status
        """,
        org_id,
        automation_id,
    )
    counts = {row["status"]: int(row["cnt"]) for row in rows}
    total = sum(counts.values())

    step_rows = await db.fetch(
        """
        SELECT s.step_id, COUNT(*) AS cnt
        FROM automation_step_executions s
        JOIN automation_executions e ON e.id = s.execution_id
        WHERE e.org_id = $1
          AND e.automation_id = $2
          AND s.status = 'succeeded'
          AND s.step_id IN (
              'opening_dm', 'wait_opening_click', 'check_follow_status',
              'send_link_dm', 'send_followup_dm'
          )
        GROUP BY s.step_id
        """,
        org_id,
        automation_id,
    )
    step_counts = {r["step_id"]: int(r["cnt"]) for r in step_rows}

    link_clicked = await db.fetchval(
        """
        SELECT COUNT(*)
        FROM automation_tracked_links
        WHERE org_id = $1
          AND automation_id = $2
          AND first_clicked_at IS NOT NULL
        """,
        org_id,
        automation_id,
    )

    emails_collected = await db.fetchval(
        """
        SELECT COUNT(*)
        FROM contact_captures
        WHERE org_id = $1
          AND automation_id = $2
          AND field_name = 'email'
        """,
        org_id,
        automation_id,
    )

    return AutomationAnalyticsResponse(
        automation_id=automation_id,
        total_executions=total,
        succeeded=counts.get("succeeded", 0),
        partially_succeeded=counts.get("partially_succeeded", 0),
        failed=counts.get("failed", 0),
        skipped=counts.get("skipped", 0),
        pending=counts.get("pending", 0),
        processing=counts.get("processing", 0),
        waiting=counts.get("waiting", 0),
        cancelled=counts.get("cancelled", 0),
        needs_attention=counts.get("needs_attention", 0),
        opening_dm_sent=step_counts.get("opening_dm", 0),
        button_clicked=step_counts.get("wait_opening_click", 0),
        follow_verified=step_counts.get("check_follow_status", 0),
        link_dm_sent=step_counts.get("send_link_dm", 0),
        link_clicked=int(link_clicked or 0),
        followup_dm_sent=step_counts.get("send_followup_dm", 0),
        emails_collected=int(emails_collected or 0),
    )


async def suspend_execution_waiting(
    db: DBExecutor,
    *,
    execution_id: UUID,
    current_step_id: str,
    waiting_reason: str,
    resume_at: datetime,
    state_data: dict[str, Any],
) -> None:
    """Pause an execution cleanly in PostgreSQL without blocking any Celery worker."""
    await db.execute(
        """
        UPDATE automation_executions
        SET status = 'waiting',
            current_step_id = $2,
            waiting_reason = $3,
            resume_at = $4,
            state_data = $5::text::jsonb
        WHERE id = $1
        """,
        execution_id,
        current_step_id,
        waiting_reason,
        resume_at,
        json.dumps(state_data),
    )


async def merge_execution_state(
    db: DBExecutor,
    *,
    execution_id: UUID,
    state_patch: dict[str, Any],
    external_actor_id: str | None = None,
    last_user_interaction_at: datetime | None = None,
) -> None:
    """Atomically merge runtime keys into `state_data` and refresh 24h interaction clock."""
    await db.execute(
        """
        UPDATE automation_executions
        SET state_data = state_data || $2::text::jsonb,
            external_actor_id = COALESCE($3, external_actor_id),
            last_user_interaction_at = COALESCE($4, last_user_interaction_at)
        WHERE id = $1
        """,
        execution_id,
        json.dumps(state_patch),
        external_actor_id,
        last_user_interaction_at,
    )


async def find_waiting_execution_by_id(
    db: DBExecutor,
    *,
    org_id: UUID,
    connected_account_id: UUID,
    execution_id: UUID,
) -> asyncpg.Record | None:
    """Exact waiting execution lookup when a signed Postback button token arrives."""
    return await db.fetchrow(
        """
        SELECT id, org_id, automation_id, connected_account_id, platform,
               trigger_type, current_step_id, waiting_reason,
               state_data::text AS state_data, last_user_interaction_at
        FROM automation_executions
        WHERE id = $1
          AND org_id = $2
          AND connected_account_id = $3
          AND status = 'waiting'
        """,
        execution_id,
        org_id,
        connected_account_id,
    )


async def find_latest_waiting_execution_for_actor(
    db: DBExecutor,
    *,
    org_id: UUID,
    connected_account_id: UUID,
    external_actor_id: str,
    waiting_reasons: tuple[str, ...],
) -> asyncpg.Record | None:
    """Match an inbound DM reply to the user's most recent waiting execution."""
    return await db.fetchrow(
        """
        SELECT id, org_id, automation_id, connected_account_id, platform,
               trigger_type, current_step_id, waiting_reason,
               state_data::text AS state_data, last_user_interaction_at
        FROM automation_executions
        WHERE org_id = $1
          AND connected_account_id = $2
          AND external_actor_id = $3
          AND status = 'waiting'
          AND waiting_reason = ANY($4::text[])
        ORDER BY updated_at DESC
        LIMIT 1
        """,
        org_id,
        connected_account_id,
        external_actor_id,
        list(waiting_reasons),
    )


async def list_due_waiting_executions(
    db: DBExecutor,
    *,
    now: datetime,
    limit: int = 100,
) -> list[asyncpg.Record]:
    """Find waiting executions whose delay timer or wait timeout has arrived."""
    return await db.fetch(
        """
        SELECT id, org_id, waiting_reason, current_step_id
        FROM automation_executions
        WHERE status = 'waiting'
          AND resume_at IS NOT NULL
          AND resume_at <= $1
        ORDER BY resume_at ASC
        LIMIT $2
        """,
        now,
        limit,
    )





async def list_stale_execution_ids(
    db: DBExecutor,
    *,
    older_than: timedelta,
    limit: int = 100,
) -> list[UUID]:
    """Find executions stuck in pending/processing after a worker crash or lost broker task."""
    rows = await db.fetch(
        """
        SELECT id
        FROM automation_executions
        WHERE status IN ('pending', 'processing')
          AND updated_at < NOW() - $1::interval
        ORDER BY updated_at ASC
        LIMIT $2
        """,
        older_than,
        limit,
    )
    return [row["id"] for row in rows]