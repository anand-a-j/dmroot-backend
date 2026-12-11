"""
Token lifecycle, run by Celery Beat (see app/workers/tasks/token_tasks.py).

- refresh_due_tokens: Instagram Login tokens that expire within the lead time
  and are at least 24h old get refreshed. The new token is encrypted before it
  is stored. An invalid token (code 190) marks the account expired; transient
  failures are simply retried on the next scheduled run.

- expire_overdue_tokens: any active account whose token has already expired is
  moved to 'expired' so the UI can ask the customer to reconnect. Covers
  Unified Login tokens that were configured to expire (they cannot be refreshed).
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from app.core.database import get_pool
from app.core.security import TokenEncryptionError, decrypt_token, encrypt_token
from app.integrations.instagram.client import InstagramClient
from app.integrations.meta import meta_constants as c
from app.integrations.meta.errors import MetaApiError, MetaAuthError
from app.integrations.meta.meta_constants import InstagramLoginSetup
from app.modules.connected_accounts import repository as repo

logger = logging.getLogger(__name__)


async def refresh_due_tokens() -> dict[str, int]:
    summary = {"checked": 0, "refreshed": 0, "expired": 0, "skipped": 0}
    db = get_pool()
    rows = await repo.list_due_for_refresh(
        db=db,
        lead=c.TOKEN_REFRESH_LEAD_TIME,
        min_age=c.TOKEN_REFRESH_MIN_AGE,
        limit=c.TOKEN_BATCH_SIZE,
    )

    for row in rows:
        summary["checked"] += 1
        account_id, org_id = row["id"], row["org_id"]
        try:
            client = InstagramClient(
                account_id=row["platform_account_id"],
                login_setup=InstagramLoginSetup.INSTAGRAM_LOGIN,
                access_token=decrypt_token(row["ciphertext"]),
            )
            refreshed = await client.refresh_token()
            issued_at = datetime.now(UTC)
            ciphertext = encrypt_token(refreshed.access_token)
            stored = await repo.update_token(
                db=db,
                org_id=org_id,
                account_id=account_id,
                ciphertext=ciphertext,
                expires_at=refreshed.expires_at,
                issued_at=issued_at,
            )
        except MetaAuthError:
            await repo.mark_expired(
                db=db,
                org_id=org_id,
                account_id=account_id,
            )
            summary["expired"] += 1
        except (MetaApiError, TokenEncryptionError) as exc:
            summary["skipped"] += 1
            logger.warning(
                "instagram_token_refresh_failed",
                extra={"account_id": str(account_id), "error": str(exc)},
            )
        else:
            if stored:
                summary["refreshed"] += 1
                # add audit log here
            else:
                summary["skipped"] += 1  # Account changed state meanwhile
    logger.info("instagram_token_refresh_run", extra=summary)
    return summary


async def expire_overdue_tokens() -> int:
    db = get_pool()
    rows = await repo.list_overdue(
        db=db,
        limit=c.TOKEN_BATCH_SIZE,
    )
    expired = 0
    for row in rows:
        if await repo.mark_expired(
            db=db,
            org_id=row["org_id"],
            account_id=row["id"],
        ):
            expired += 1
            # Add audit here
    if expired:
        logger.info(
            "instagram_overdue_tokens_expired",
            extra={
                "count": expired,
            },
        )
    return expired
