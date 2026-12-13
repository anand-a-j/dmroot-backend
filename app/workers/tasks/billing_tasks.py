"""
Scheduled billing and entitlement tasks (Celery Beat).

All tasks are thin wrappers that delegate business logic to BillingService
and EntitlementService via the persistent worker event loop (`run_async`).
"""

from __future__ import annotations

from app.modules.billing.service import billing_service
from app.modules.entitlements.service import entitlement_service
from app.workers.celery_app import celery_app
from app.workers.runtime import run_async


@celery_app.task(
    name="billing.apply_scheduled_plan_changes",
    max_retries=0,
    time_limit=300,
)
def apply_scheduled_plan_changes() -> dict[str, int]:
    """Apply pending downgrades / interval changes at renewal respecting cancellation precedence."""
    return run_async(billing_service.apply_pending_plan_changes())


@celery_app.task(
    name="billing.expire_subscriptions",
    max_retries=0,
    time_limit=300,
)
def expire_subscriptions() -> dict[str, int]:
    """Transition expired trials, manual/active subscriptions, past-due grace expirations, and scheduled cancellations."""
    return run_async(billing_service.process_expirations())


@celery_app.task(
    name="billing.expire_topups",
    max_retries=0,
    time_limit=300,
)
def expire_topups() -> int:
    """Invalidate entitlement caches for organizations with newly expired top-up/override grants."""
    return run_async(entitlement_service.process_expired_overrides())


@celery_app.task(
    name="billing.reconcile_usage",
    max_retries=0,
    time_limit=600,
)
def reconcile_usage() -> dict[str, int]:
    """Reconcile usage_periods against authoritative usage_events and flag stale reservations."""
    summary = run_async(entitlement_service.reconcile_usage_periods())
    return summary.model_dump()


@celery_app.task(
    name="billing.retry_failed_webhooks",
    max_retries=0,
    time_limit=300,
)
def retry_failed_webhooks() -> dict[str, int]:
    """Retry eligible failed billing webhook events idempotently."""
    return run_async(billing_service.retry_failed_webhooks())
