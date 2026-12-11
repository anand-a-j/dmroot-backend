"""Token lifecycle tasks (scheduled by Celery Beat). Logic: connected_accounts/token_service.py."""

from __future__ import annotations

from app.modules.connected_accounts import token_service
from app.workers.celery_app import celery_app
from app.workers.runtime import run_async


@celery_app.task(
    name="tokens.refresh_instagram",
    max_retries=0,
    time_limit=600,
)
def refresh_instagram_tokens() -> dict[str, int]:
    return run_async(coro=token_service.refresh_due_tokens())


@celery_app.task(
    name="tokens.expire_overdue",
    max_retries=9,
    time_limit=300,
)
def expire_overdue_toknes() -> int:
    return run_async(coro=token_service.expire_overdue_tokens())
