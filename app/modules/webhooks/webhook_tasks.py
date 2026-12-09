"""
Webhook tasks. Thin wrappers only: the logic lives in app/modules/webhooks/.

Retry policy for ``webhooks.process_event``:
  - the task records every failure on the event row, then retries with
    exponential backoff and jitter;
  - after WEBHOOK_MAX_ATTEMPTS the event is marked 'dead' (dead-letter) and
    logged at ERROR; the task then ends without retrying;
  - an overall timeout stops a stuck run; the hard Celery time limit is the
    last backstop.
"""

from __future__ import annotations

import asyncio
import random
from uuid import UUID

from app.integrations.meta import meta_constants as c
from app.modules.webhooks import maintenance
from app.modules.webhooks.processing import process_event
from app.workers.celery_app import celery_app
from app.workers.runtime import run_async


@celery_app.task(
    bind=True,
    name=c.TASK_PROCESS_WEBHOOK_EVENT,
    max_retries=c.WEBHOOK_MAX_ATTEMPTS,
    time_limit=c.WEBHOOK_TASK_HARD_TIME_LIMIT_SECONDS,
)
def process_webhook_event(self, event_id: str) -> str:
    try:
        return run_async(
            coro=asyncio.wait_for(
                process_event(UUID(event_id)), timeout=c.WEBHOOK_TASK_TIMEOUT_SECONDS
            )
        )
    except Exception as exc:
        backoff = min(
            c.WEBHOOK_RETRY_MAX_SECONDS,
            c.WEBHOOK_RETRY_BASE_SECONDS * (2**self.request.retries),
        )
        raise self.retry(exc=exc, countdown=backoff * random.uniform(0.8, 1.2)) from exc


@celery_app.task(name="webhooks.requeue_stale_events")
def requeue_stale_events() -> int:
    return run_async(maintenance.requeue_stale_events())


@celery_app.task(name="webhooks.purge_old_events")
def purge_old_events() -> int:
    return run_async(maintenance.purge_old_events())
