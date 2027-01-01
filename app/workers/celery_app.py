"""
Celery application (workers and Beat).

Run (from the project root):

    celery -A app.workers.celery_app worker -Q webhooks,automations,default -l info
    celery -A app.workers.celery_app beat -l info        # exactly ONE instance

remember: on Windows local dev, always add `-P solo`!)
Run workers and Beat as separate containers, not inside the API process.

Webhook work has its own queue so a webhook backlog can never starve other
background work (and the reverse).

If you already have a Celery app in this folder, merge the ``include`` list,
the task_routes entry and the beat_schedule into it instead of using this file.
"""

from celery import Celery
from celery.schedules import crontab

from app.core.config import settings
from app.integrations.meta import meta_constants as c

celery_app = Celery(
    "dmroot",
    broker=settings.celery_broker_url,
    backend=settings.celery_result_backend,
    include=[
        "app.modules.webhooks.webhook_tasks",
        "app.modules.connected_accounts.token_task",
        "app.workers.tasks.billing_tasks",
        "app.workers.tasks.automation_tasks",
    ],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_ignore_result=True,  # our tasks record outcomes in PostgreSQL
    # At-least-once delivery: a task lost with its worker is redelivered.
    #  # Every task is idempotent, so a duplicate run is harmless.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_default_queue="default",
    task_routes={
        "webhooks.*": {"queue": c.WEBHOOK_QUEUE},
        "automations.*": {"queue": "automations"},
    },
    broker_connection_retry_on_startup=True,
    beat_schedule={
        "requeue-stale-webhook-events": {
            "task": "webhooks.requeue_stale_events",
            "schedule": 120.0,
        },
        "purge-webhook-events": {
            "task": "webhooks.purge_old_events",
            "schedule": crontab(minute=30, hour=3),
        },
        "refresh-instagram-tokens": {
            "task": "tokens.refresh_instagram",
            "schedule": crontab(minute=0, hour="*/6"),
        },
        "expire-overdue-tokens": {
            "task": "tokens.expire_overdue",
            "schedule": crontab(minute=15),
        },
        "billing-apply-scheduled-plan-changes": {
            "task": "billing.apply_scheduled_plan_changes",
            "schedule": crontab(minute=5),
        },
        "billing-expire-subscriptions": {
            "task": "billing.expire_subscriptions",
            "schedule": crontab(minute=10),
        },
        "billing-expire-topups": {
            "task": "billing.expire_topups",
            "schedule": crontab(minute=20),
        },
        "billing-reconcile-usage": {
            "task": "billing.reconcile_usage",
            "schedule": crontab(minute=35),
        },
        "billing-retry-failed-webhooks": {
            "task": "billing.retry_failed_webhooks",
            "schedule": crontab(minute="*/10"),
        },
        # automation
        "automations-sweep-stale-executions": {
            "task": "automations.sweep_stale_executions",
            "schedule": 300.0,  # Run every 5 minutes
        },
        "automations-resume-due-waiting": {
            "task": "automations.resume_due_waiting",
            "schedule": 60.0,  # Run every 60 seconds
        },
    },
)


# Registers startup/shutdown handling for the per-process event loop and pools.
import app.workers.runtime  # noqa: E402,F401
