"""
Process one stored webhook event. Called by the Celery task.

Lessons applied from the reference worker: the job carries only an ID; the
worker reloads state and re-checks that the account is still active; permanent
problems are recorded and not retried; transient ones are retried.

Idempotency: ``claim_for_processing`` lets exactly one worker take an event.
Finished events and events under a fresh lease return "noop".

Outcomes recorded on the row: processed, skipped, failed (will retry), dead
(gave up; needs a human or a manual requeue).
"""

from __future__ import annotations

import json
import logging
from uuid import UUID

from app.core.database import get_pool
from app.integrations.meta import meta_constants as c
from app.integrations.meta.errors import MetaApiError
from app.integrations.instagram.webhook_parser import to_inbound_event
from app.modules.webhooks import repository as repo
from app.modules.webhooks.dispatcher import PermanentEventError, dispatch_inbound_event

logger = logging.getLogger(__name__)


def _describe(exc: Exception) -> str:
    # Stored in the DB: class name only, except Meta errors (no secrets or PII by design).
    return str(exc) if isinstance(exc, MetaApiError) else type(exc).__name__


async def _record(event_id: UUID, status: str, error: str | None = None) -> None:
    db = get_pool()
    await repo.set_outcome(
        db=db,
        status=status,
        event_id=event_id,
        error=error,
    )


async def process_event(event_id: UUID) -> str:
    """Returns "processed", "skipped", "dead" or "noop". Raises to request a retry."""
    db = get_pool()
    row = await repo.claim_for_processing(
        db=db,
        event_id=event_id,
        lease=c.WEBHOOK_PROCESSING_LEASE,
    )
    if row is None:
        return "noop"

    attempts: int = row["attempts"]
    try:
        status, reason = await _handle(row)
    except PermanentEventError as exc:
        await _record(
            event_id=event_id,
            status="dead",
            error=_describe(exc=exc),
        )
        logger.error(
            "webhook_event_dead",
            extra={"event_id": str(event_id), "reason": "permanent"},
        )
        return "dead"
    except Exception as exc:
        if attempts >= c.WEBHOOK_MAX_ATTEMPTS:
            await _record(
                event_id=event_id,
                status="dead",
                error=_describe(exc=exc),
            )
            logger.error(
                "webhook_event_dead",
                extra={
                    "event_id": str(event_id),
                    "reason": "max_attempts",
                    "attempts": attempts,
                },
            )
            return "dead"
        await _record(
            event_id=event_id,
            status="failed",
            error=_describe(exc=exc),
        )
        await _record(event_id, "failed", _describe(exc))
        logger.warning(
            "webhook_event_failed",
            extra={
                "event_id": str(event_id),
                "attempts": attempts,
                "error": _describe(exc),
            },
        )
        raise

    await _record(event_id, status, reason)
    return status


async def _handle(row) -> tuple[str, str | None]:
    db = get_pool()
    account_status = await repo.find_active_account(
        db=db,
        platform=row["platform"],
        platform_account_id=row["connected_account_id"],
    )

    if account_status != "active":
        return "skipped", "account_inactive"

    payload = json.loads(row["payload"])
    inbound = to_inbound_event(
        event_type=row["event_type"],
        external_account_id=str(payload.get("entry_id", "")),
        external_event_id=row["dedupe_key"].split(":", 1)[-1],
        payload=payload,
        org_id=row["org_id"],
        connected_account_id=row["connected_account_id"],
        webhook_event_id=row["id"],
    )
    if inbound is None:
        return "skipped", "own_activity"

    await dispatch_inbound_event(inbound)
    return "processed", None
