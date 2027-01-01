# WHAT THIS CODE DOES:
#     Thin Celery task wrappers for running one automation execution and for
#     sweeping stuck executions after worker crashes.

# WHY IT EXISTS:
#     1. Keeps Celery tasks thin (all logic stays inside `AutomationExecutor`).
#     2. Separate `automations` queue prevents a burst of slow Meta API replies
#        from ever starving fast webhook ingestion on the `webhooks` queue!
#     3. Only retries `RetryableStepError` (rate limit / explicit backoff) with
#        the exact `retry_after_seconds` countdown—never blindly retries uncertain
#        timeouts!


from __future__ import annotations

import asyncio
from uuid import UUID

from app.modules.automations.engine.executor import (
    TASK_EXECUTE_AUTOMATION,
    TASK_RESUME_DUE_WAITING,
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
                fut=automation_executor.execute_run(UUID(execution_id)),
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


@celery_app.task(
    name=TASK_RESUME_DUE_WAITING,
    max_retries=0,
    time_limit=120,
)
def resume_due_waiting() -> int:
    """Periodic Beat job waking due delay timers & expired wait steps."""
    return run_async(automation_executor.resume_due_waiting_executions())
