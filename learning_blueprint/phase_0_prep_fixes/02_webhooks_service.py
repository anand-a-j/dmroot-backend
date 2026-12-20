"""
===============================================================================
LEARNING BLUEPRINT — PHASE 0, STEP 2
===============================================================================
WHERE TO ADD / UPDATE:
    app/modules/webhooks/service.py

WHAT THIS CODE DOES:
    Handles inbound Instagram webhook ingestion (signature verification ->
    event splitting -> tenant resolution -> deduplicated persistence ->
    Celery task enqueue) and Meta compliance callbacks (deauthorize & data deletion).

WHY IT EXISTS & BUGS FIXED:
    1. TRANSACTION CONNECTION BUG (CRITICAL!):
       Previously, `handle_instagram_webhook()`, `handle_deauthorize()`, and
       `handle_data_deletion()` opened `async with get_pool().acquire() as conn, conn.transaction():`
       and then passed `db=get_pool()` instead of `db=conn`!
       WHY that's dangerous: calling `get_pool()` checks out a DIFFERENT
       connection outside the transaction, meaning:
         - Rollbacks don't roll back your writes!
         - Nested savepoints (`async with conn.transaction():`) do nothing!
         - Under load, holding 1 idle `conn` while requesting another from the
           same pool can cause **connection-pool deadlock**!
       Fix: Always use `async with transaction() as conn:` (from `app.core.database`)
       and pass `db=conn` to every repository call inside the block.

    2. NAMEERROR BUG IN `handle_deauthorize()`:
       Previously returned `len(row)` outside the loop (crashing with
       `UnboundLocalError` whenever `rows` was empty, or returning column count
       instead of number of affected accounts!). Fixed to `return len(rows)`.

HOW TO APPLY MANUALLY:
    Update `app/modules/webhooks/service.py` to match the transaction handling
    (`db=conn`) and `handle_deauthorize()` fix below.
===============================================================================
"""

from __future__ import annotations

import json
import logging
import secrets
from typing import Any
from urllib.parse import parse_qs
from uuid import UUID

from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.database import get_pool, transaction
from app.integrations.instagram.webhook_parser import split_instagram_payload
from app.integrations.meta import meta_constants as c
from app.integrations.meta.signature import parse_signed_request, verify_signature
from app.modules.connected_accounts import repository as accounts_repo
from app.modules.webhooks import repository as repo
from app.workers.celery_app import celery_app

logger = logging.getLogger(__name__)

_UNSET: Any = object()


class InvalidWebhookSignature(Exception):
    pass


class MalformedWebhook(Exception):
    pass


class InvalidSignedRequest(Exception):
    pass


def _signing_secrets() -> list[str]:
    """Every configured Meta app secret (Instagram Login + Unified Login)."""
    found: list[str] = []
    for secret in (settings.instagram_app_secret, settings.meta_app_secret):
        if secret is not None and secret.get_secret_value().strip():
            found.append(secret.get_secret_value())
    return found


# -----------------------------------------------------------------------------
# Receive Inbound Instagram Webhook
# -----------------------------------------------------------------------------
async def handle_instagram_webhook(raw_body: bytes, signature: str | None) -> int:
    """Validate and persist a webhook batch, then enqueue 1 Celery job per new event."""
    candidates = _signing_secrets()
    if not candidates:
        logger.error("webhook_rejected_no_app_secret_configured")
        raise InvalidWebhookSignature()
    if not verify_signature(raw_body, signature, candidates):
        raise InvalidWebhookSignature()

    try:
        body = json.loads(raw_body)
    except ValueError:
        raise MalformedWebhook() from None
    if not isinstance(body, dict):
        raise MalformedWebhook()

    raw_events = split_instagram_payload(body)
    if not raw_events:
        return 0

    new_ids: list[UUID] = []
    unknown_account = 0
    accounts: dict[str, Any] = {}

    # FIXED IN PHASE 0: use `transaction() as conn` and pass `db=conn` everywhere inside.
    async with transaction() as conn:
        for event in raw_events:
            account = accounts.get(event.external_account_id, _UNSET)
            if account is _UNSET:
                account = await repo.find_active_account(
                    db=conn,
                    platform=event.platform,
                    platform_account_id=event.external_account_id,
                )
                accounts[event.external_account_id] = account
            if account is None:
                unknown_account += 1
                continue
            event_id = await repo.insert_event(
                db=conn,
                platform=event.platform,
                org_id=account["org_id"],
                connected_account_id=account["id"],
                event_type=event.event_type,
                dedupe_key=event.dedupe_key,
                payload=event.payload,
            )
            if event_id is not None:
                new_ids.append(event_id)

    # IMPORTANT: Enqueue ONLY AFTER the DB transaction commits so workers
    # never try to read uncommitted rows.
    await _enqueue(new_ids)
    logger.info(
        "instagram_webhook_received",
        extra={
            "events": len(raw_events),
            "queued": len(new_ids),
            "duplicates": len(raw_events) - unknown_account - len(new_ids),
            "unknown_account": unknown_account,
        },
    )
    return len(new_ids)


async def _enqueue(event_ids: list[UUID]) -> None:
    for event_id in event_ids:
        try:
            await run_in_threadpool(
                celery_app.send_task,
                c.TASK_PROCESS_WEBHOOK_EVENT,
                args=[str(event_id)],
                queue=c.WEBHOOK_QUEUE,
            )
        except Exception:
            # Event row remains 'received'; the Beat sweeper will requeue it.
            logger.exception(
                "webhook_enqueue_failed", extra={"event_id": str(event_id)}
            )


# -----------------------------------------------------------------------------
# Meta Compliance Callbacks
# -----------------------------------------------------------------------------
def _user_id_from_signed_request(raw_body: bytes) -> str:
    try:
        form = parse_qs(
            raw_body.decode("utf-8"),
            keep_blank_values=False,
        )
    except UnicodeDecodeError:
        raise InvalidSignedRequest() from None

    signed = (form.get("signed_request") or [""])[0]
    candidates = _signing_secrets()
    payload = (
        parse_signed_request(
            signed_request=signed,
            secrets=candidates,
        )
        if signed and candidates
        else None
    )
    user_id = payload.get("user_id") if payload else None
    if not user_id:
        raise InvalidSignedRequest()
    return str(user_id)


async def handle_deauthorize(raw_body: bytes) -> int:
    """Disconnect accounts when a user revokes the app inside Instagram/Facebook."""
    user_id = _user_id_from_signed_request(raw_body=raw_body)

    # FIXED IN PHASE 0: pass `db=conn` and return `len(rows)` (was `len(row)`).
    async with transaction() as conn:
        rows = await accounts_repo.deauthorize_by_platform_account(
            db=conn,
            platform=c.PLATFORM_INSTAGRAM,
            platform_account_id=user_id,
            scrub_profile=False,
        )

    if not rows:
        logger.warning("instagram_deauthorize_no_matching_account")
    return len(rows)


async def handle_data_deletion(raw_body: bytes) -> str:
    """Disconnect, scrub profile metadata, delete stored webhook PII, and record status."""
    user_id = _user_id_from_signed_request(raw_body=raw_body)
    code = secrets.token_urlsafe(16)

    # FIXED IN PHASE 0: pass `db=conn` so the inner savepoint works properly.
    async with transaction() as conn:
        await repo.create_deletion_request(
            db=conn,
            code=code,
            platform=c.PLATFORM_INSTAGRAM,
            external_user_id=user_id,
        )
        try:
            # Savepoint: if deletion fails, only this inner block rolls back,
            # allowing us to persist status='failed' on data_deletion_requests.
            async with conn.transaction():
                accounts = await accounts_repo.deauthorize_by_platform_account(
                    db=conn,
                    platform=c.PLATFORM_INSTAGRAM,
                    platform_account_id=user_id,
                    scrub_profile=True,
                )
                await repo.delete_events_for_accounts(
                    db=conn,
                    account_ids=[row["id"] for row in accounts],
                )
            await repo.finish_deletion_request(
                db=conn,
                code=code,
                status="completed",
                accounts_affected=len(accounts),
            )
        except Exception:
            logger.exception(
                "data_deletion_failed",
                extra={"confirmation_code": code},
            )
            await repo.finish_deletion_request(
                db=conn,
                code=code,
                status="failed",
                error="deletion failed",
            )
    return code


async def get_deletion_status(code: str) -> dict[str, Any] | None:
    row = await repo.get_deletion_request(
        db=get_pool(),
        code=code,
    )
    if row is None:
        return None
    return {
        "status": row["status"],
        "requested_at": row["requested_at"].isoformat(),
        "completed_at": row["completed_at"].isoformat()
        if row["completed_at"]
        else None,
    }
