"""
Scheduled webhook housekeeping (Celery Beat).

requeue_stale_events  Events saved but never queued (broker was down when the
                      webhook arrived), or failed and lost their retry. Safe
                      to enqueue twice: processing is idempotent.

purge_old_events      Deletes finished events past retention.
"""

from __future__ import annotations

import logging

from app.core.database import get_pool
from app.integrations.meta import meta_constants as c
from app.modules.webhooks import repository as repo
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


async def requeue_stale_events() -> int:
    db = get_pool()
    event_ids = await repo.list_stale(
        db=db,
        received_after=c.WEBHOOK_STALE_RECEIVED_AFTER,
        failed_after=c.WEBHOOK_STALE_FAILED_AFTER,
        max_attempts=c.WEBHOOK_MAX_ATTEMPTS,
        limit=c.WEBHOOK_REQUEUE_BATCH_SIZE,
    )

    for event_id in event_ids:
        celery_app.send_task(
            c.TASK_PROCESS_WEBHOOK_EVENT,
            args=[str(event_id)],
            queue=c.WEBHOOK_QUEUE,
        )
    if event_ids:
        logger.warning("webhook_events_requeued", extra={"count": len(event_ids)})
    return len(event_ids)


async def purge_old_events() -> int:
    db = get_pool()
    deleted = await repo.purge_old(
        db=db,
        retention_days=c.WEBHOOK_EVENT_RETENTION_DAYS,
    )
    logger.info("webhook_events_purged", extra={"count": deleted})
    return deleted
