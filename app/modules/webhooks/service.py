"""
Webhook workflows: receive Instagram events, handle Meta compliance callbacks.

Receive flow (must stay fast; Meta unsubscribes apps whose endpoint keeps failing):
  verify signature on the RAW body -> split into events -> resolve the tenant
  per event -> insert with a unique dedupe key (duplicates are dropped) ->
  commit -> enqueue one Celery task per NEW event -> return.
If enqueueing fails the event stays 'received' and the sweeper requeues it, so
the endpoint still answers 200 and nothing is lost.

Never log message text, comment text or usernames.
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
from app.core.database import get_pool
from app.integrations.instagram.webhook_parser import split_instagram_payload
from app.integrations.meta import meta_constants as c
from app.integrations.meta.signature import parse_signed_request, verify_signature
from app.modules.connected_accounts import repository as accounts_repo
from app.modules.webhooks import repository as repo
from app.workers.celery_app import celery_app

# TODO: add audit logging here

logger = logging.getLogger(__name__)

_UNSET: Any = object()


class InvalidWebhookSignature(Exception):
    pass


class MalformedWebhook(Exception):
    pass


class InvalidSignedRequest(Exception):
    pass


def _signing_secrets() -> list[str]:
    """Every configured app secret. Which one signs Instagram webhooks is still
    to be confirmed in development, so all are accepted."""
    found: list[str] = []
    for secret in (settings.instagram_app_secret, settings.meta_app_secret):
        if secret is not None and secret.get_secret_value().strip():
            found.append(secret.get_secret_value())
    return found


# Receive
# ---------------------------------------------------------------------------
async def handle_instagram_webhook(raw_body: bytes, signature: str | None) -> int:
    """Validate and store a webhook. Returns how many NEW events were queued."""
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

    async with get_pool().acquire() as conn, conn.transaction():
        for event in raw_events:
            account = accounts.get(event.external_account_id, _UNSET)
            if account is _UNSET:
                account = await repo.find_active_account(
                    db=get_pool(),
                    platform=event.platform,
                    platform_account_id=event.external_account_id,
                )
                accounts[event.external_account_id] = account
            if account is None:
                unknown_account += 1
                continue
            event_id = await repo.insert_event(
                db=get_pool(),
                platform=event.platform,
                org_id=account["org_id"],
                connected_account_id=account["id"],
                event_type=event.event_type,
                dedupe_key=event.dedupe_key,
                payload=event.payload,
            )
            if event_id is not None:
                new_ids.append(event_id)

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
            # send_task publishes synchronously; keep it off the event loop.
            await run_in_threadpool(
                celery_app.send_task,
                c.TASK_PROCESS_WEBHOOK_EVENT,
                args=[str(event_id)],
                queue=c.WEBHOOK_QUEUE,
            )
        except Exception:
            # Row stays 'received'; the Beat sweeper will queue it.
            logger.exception(
                "webhook_enqueue_failed", extra={"event_id": str(event_id)}
            )


# Meta compliance callbacks
# ---------------------------------------------------------------------------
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
    """The user removed the app in Instagram/Facebook: disconnect their account(s).

    Returns the number of accounts affected. Zero is not an error (for Unified
    Login Meta may send an ID that is not our Instagram account ID; confirm in
    development).
    """
    user_id = _user_id_from_signed_request(raw_body=raw_body)

    async with get_pool().acquire() as conn, conn.transaction():
        rows = await accounts_repo.deauthorize_by_platform_account(
            db=get_pool(),
            platform=c.PLATFORM_INSTAGRAM,
            platform_account_id=user_id,
            scrub_profile=False,
        )
    for row in rows:
        if not rows:
            logger.warning("instagram_deauthorize_no_matching_account")
    return len(row)


async def handle_data_deletion(raw_body: bytes) -> str:
    """
    Delete what we hold for this user. Returns the confirmation code.

    Today that is: disconnect, drop the token, blank username and account name,
    delete stored webhook events. Add future customer-data tables (contacts,
    conversations, leads) to the transaction below when they exist.
    """
    user_id = _user_id_from_signed_request(raw_body=raw_body)
    code = secrets.token_urlsafe(16)

    async with get_pool().acquire() as conn, conn.transaction():
        await repo.create_deletion_request(
            db=get_pool(),
            code=code,
            platform=c.PLATFORM_INSTAGRAM,
            external_user_id=user_id,
        )
        try:
            async with conn.transaction():
                accounts = await accounts_repo.deauthorize_by_platform_account(
                    db=get_pool(),
                    platform=c.PLATFORM_INSTAGRAM,
                    platform_account_id=user_id,
                    scrub_profile=True,
                )
                await repo.delete_events_for_accounts(
                    db=get_pool(), account_ids=[row["id"] for row in accounts]
                )
            await repo.finish_deletion_request(
                db=get_pool(),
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
                db=get_pool(),
                code=code,
                status="failed",
                error="deletion failed",
            )
        return code


async def get_deletion_status(code: str) -> dict[str, Any] | None:
    async with get_pool().acquire() as conn:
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
