"""
===============================================================================
LEARNING BLUEPRINT — PHASE 0, STEP 3
===============================================================================
WHERE TO ADD / UPDATE:
    app/modules/webhooks/processing.py

WHAT THIS CODE DOES:
    Processes one stored `webhook_events` row inside the Celery worker:
    claims a processing lease -> verifies the connected account is still
    active -> parses the stored JSON into a normalized `InboundEvent` ->
    dispatches it to registered automation handlers -> records the outcome.

WHY IT EXISTS & BUGS FIXED:
    1. CRITICAL SKIP BUG (lines 109–116 of existing file):
       Previously called:
           account_status = await repo.find_active_account(
               db=db,
               platform=row["platform"],
               platform_account_id=row["connected_account_id"],  # <-- WRONG! UUID != external IG ID!
           )
           if account_status != "active":  # <-- WRONG! find_active_account returns Record or None, NEVER "active"!
       Because a Record is never equal to the string "active", 100% of webhook
       events were silently marked "skipped / account_inactive" and NEVER reached
       the automation dispatcher!
       Fix: Call `await repo.is_connected_account_active(db=db, org_id=row["org_id"], account_id=row["connected_account_id"])`.

    2. DUPLICATE DB WRITE BUG (lines 87–92 of existing file):
       Called `await _record(..., status="failed", ...)` twice in a row on failure.
       Fix: Call `_record()` once.

HOW TO APPLY MANUALLY:
    Replace lines 87–116 in `app/modules/webhooks/processing.py` using this reference.
===============================================================================
"""

from __future__ import annotations

import json
import logging
from uuid import UUID

from app.core.database import get_pool
from app.integrations.instagram.webhook_parser import to_inbound_event
from app.integrations.meta import meta_constants as c
from app.integrations.meta.errors import MetaApiError
from app.modules.webhooks import repository as repo
from app.modules.webhooks.dispatcher import PermanentEventError, dispatch_inbound_event

logger = logging.getLogger(__name__)


def _describe(exc: Exception) -> str:
    # Store only safe error info in DB (never raw PII or secrets).
    return str(exc) if isinstance(exc, MetaApiError) else type(exc).__name__


async def _record(event_id: UUID, status: str, error: str | None = None) -> None:
    await repo.set_outcome(
        db=get_pool(),
        status=status,
        event_id=event_id,
        error=error,
    )


async def process_event(event_id: UUID) -> str:
    """Returns 'processed', 'skipped', 'dead', or 'noop'. Raises to trigger Celery retry."""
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

        # FIXED IN PHASE 0: single DB write (removed duplicate `_record` call).
        await _record(
            event_id=event_id,
            status="failed",
            error=_describe(exc=exc),
        )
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

    # FIXED IN PHASE 0: check internal account UUID + org_id directly.
    is_active = await repo.is_connected_account_active(
        db=db,
        org_id=row["org_id"],
        account_id=row["connected_account_id"],
    )
    if not is_active:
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
