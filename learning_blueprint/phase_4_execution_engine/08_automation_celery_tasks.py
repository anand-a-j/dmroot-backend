"""
===============================================================================
LEARNING BLUEPRINT — PHASE 4, STEP 8
===============================================================================
WHERE TO ADD / UPDATE:
    1. Create: `app/workers/tasks/automation_tasks.py` (exact code below)
    2. Update: `app/workers/celery_app.py`:
       - Add `"app.workers.tasks.automation_tasks"` to `include=[...]`
       - Add `"automations.*": {"queue": "automations"}` to `task_routes`
       - Add this Beat schedule entry:
           "automations-sweep-stale-executions": {
               "task": "automations.sweep_stale_executions",
               "schedule": 300.0,  # every 5 minutes
           }
       - Start your worker listening to all 3 queues:
           celery -A app.workers.celery_app worker -Q webhooks,automations,default -l info -P solo

WHAT THIS CODE DOES:
    Thin Celery task wrappers for running one automation execution and for
    sweeping stuck executions after worker crashes.

WHY IT EXISTS:
    1. Keeps Celery tasks thin (all logic stays inside `AutomationExecutor`).
    2. Separate `automations` queue prevents a burst of slow Meta API replies
       from ever starving fast webhook ingestion on the `webhooks` queue!
    3. Only retries `RetryableStepError` (rate limit / explicit backoff) with
       the exact `retry_after_seconds` countdown—never blindly retries uncertain
       timeouts!
===============================================================================
"""

from __future__ import annotations

import asyncio
from uuid import UUID

from app.modules.automations.engine.executor import (
    TASK_EXECUTE_AUTOMATION,
    RetryableStepError,
    automation_executor,
)
from app.workers.celery_app import celery_app
from app.workers.runtime import run_async


@celery_app.task(
    bind=True,
    name=TASK_EXECUTE_AUTOMATION,
    max_retries=5,
    time_limit=90,
)
def execute_automation_run(self, execution_id: str) -> str:
    """Execute one persisted automation_executions row asynchronously."""
    try:
        status = run_async(
            asyncio.wait_for(
                automation_executor.execute_run(UUID(execution_id)),
                timeout=60,
            )
        )
        return status.value
    except RetryableStepError as exc:
        raise self.retry(exc=exc, countdown=exc.retry_after_seconds) from exc


@celery_app.task(
    name="automations.sweep_stale_executions",
    max_retries=0,
    time_limit=120,
)
def sweep_stale_executions() -> int:
    """Periodic Beat job requeuing executions left stuck after a worker crash."""
    return run_async(automation_executor.sweep_stale_executions())
