"""
===============================================================================
PHASE 5.5 — STEP 3: CRITICAL META OAUTH & CONNECTED ACCOUNTS BUG FIXES
===============================================================================

WHERE TO UPDATE:
    1. `app/integrations/instagram/oauth.py`
       - FIX 1 (SHOWSTOPPER): Line 96 `"redirect_url"` -> `"redirect_uri"`
         (Meta's OAuth authorize endpoint strictly requires `redirect_uri`!)
       - FIX 2 (SHOWSTOPPER): Line 127 `entry.get("premissions")` -> `entry.get("permissions")`
         (That typo made 100% of Instagram Login OAuth callbacks fail with
         `missing_permissions`!)
       - FIX 3 (SHOWSTOPPER): Lines 254–260 in `UnifiedLoginStrategy.complete`:
         `accounts = await graph_request(...)` was accidentally indented inside
         `if expires_at is None:` -> caused `UnboundLocalError`! Dedent it so
         it ALWAYS runs!
       - FIX 4: Rename dataclass field `grandted_permissions` -> `granted_permissions`
         (and remove unused `timezone` import).
    2. `app/modules/connected_accounts/providers/instagram/bridge.py`
       - Update `grant.grandted_permissions` -> `grant.granted_permissions` (lines 84 & 101 & 135).
         (Also update the same spelling in `tests/integration/test_entitlements_and_concurrency.py`!)
    3. `app/modules/connected_accounts/providers/instagram/oauth_service.py`
       - Line 161: `"invaild_state"` -> `"invalid_state"`.
       - Line 22: remove unused `from datetime import timedelta`.
    4. `app/modules/connected_accounts/repository.py`
       - FIX 5 (SHOWSTOPPER): In `set_auth_details()`, add `webhook_subscribed_at = NOW()`!
         Without this, `webhook_subscribed_at` stayed `NULL` even after
         `client.subscribe_webhooks()` succeeded, so `POST /automations/{id}/activate`
         ALWAYS failed with `WEBHOOK_NOT_SUBSCRIBED`!
       - FIX 6 (SHOWSTOPPER): In `list_by_org()`, `asyncpg` returns `metadata`
         (JSONB) as a `str` (`'{}'`). Calling `ConnectedAccountResponse.model_validate(dict(row))`
         crashed `GET /api/v1/connected-accounts` with Pydantic `ValidationError`!
         Use a clean helper `_row_to_account(row)` that explicitly runs
         `json.loads(data["metadata"])` when it is a string!
       - CLEANUP: Delete the 315 lines of commented-out dead code (lines 402–487
         and lines 889–1119).
    5. `app/modules/connected_accounts/service.py`
       - Answers your `zz_todo` question ("need to verify instagram api level
         disconnect required or not"): YES! Best-effort unsubscribe from Meta
         webhooks BEFORE disconnecting locally so Meta stops hammering your
         webhook endpoint for a disconnected account.
       - Remove unused `datetime`, `Any` imports.
    6. `app/modules/connected_accounts/token_task.py`
       - Change `max_retries=9` -> `max_retries=0` (Beat runs this hourly anyway!).
       - Fix function name `expire_overdue_toknes` -> `expire_overdue_tokens`.

WHY IT EXISTS:
    Without Fixes 1, 2, 3, 5, and 6, your very first live Meta OAuth login,
    connected-account list view, and automation activation would all crash!
===============================================================================
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import asyncpg

# =============================================================================
# FIX 1–4: EXACT DIFFS FOR `app/integrations/instagram/oauth.py`
# =============================================================================
# (A) Line 21: remove unused `timezone`:
#     from datetime import UTC, datetime, timedelta
#
# (B) Line 51 (`ConnectionGrant`): rename typo:
#     granted_permissions: tuple[str, ...]
#
# (C) Line 96 (`InstagramLoginStrategy.build_authorize_url`):
#     CHANGE:
#         "redirect_url": settings.meta_oauth_redirect_uri,
#     TO:
#         "redirect_uri": settings.meta_oauth_redirect_uri,
#
# (D) Lines 127–128 (`InstagramLoginStrategy.complete`):
#     CHANGE:
#         grandted = _split_permissions(entry.get("premissions"))
#         _require_permissions(grandted, c.INSTAGRAM_LOGIN_SCOPES)
#     TO:
#         granted = _split_permissions(entry.get("permissions"))
#         _require_permissions(granted, c.INSTAGRAM_LOGIN_SCOPES)
#
#     And at line 173:
#         granted_permissions=tuple(granted),
#
# (E) Lines 248–264 (`UnifiedLoginStrategy.complete`) — FIX INDENTATION CRASH!:
#     CHANGE:
#         expires_at = _expiry(exchanged.data.get("expires_in"), now)
#         if expires_at is None:
#             raw_expiry = debug.get("expires_at")
#             if isinstance(raw_expiry, (int, float)) and raw_expiry > 0:
#                 expires_at = datetime.fromtimestamp(raw_expiry, tz=UTC)
#
#                 # Which Instagram accounts did the user attach? Possibly several.
#                 accounts = await graph_request(
#                     "GET",
#                     f"{base}/me/assigned_instagram_accounts",
#                     params={"fields": "id,username,name"},
#                     access_token=token,
#                 )
#         items = accounts.data.get("data")
#
#     TO (notice `accounts = await graph_request(...)` is dedented to 8 spaces!):
#         expires_at = _expiry(exchanged.data.get("expires_in"), now)
#         if expires_at is None:
#             raw_expiry = debug.get("expires_at")
#             if isinstance(raw_expiry, (int, float)) and raw_expiry > 0:
#                 expires_at = datetime.fromtimestamp(raw_expiry, tz=UTC)
#
#         # Which Instagram accounts did the user attach? Possibly several.
#         accounts = await graph_request(
#             "GET",
#             f"{base}/me/assigned_instagram_accounts",
#             params={"fields": "id,username,name"},
#             access_token=token,
#         )
#         items = accounts.data.get("data")
#
#     And at line 277:
#         granted_permissions=tuple(scopes),


# =============================================================================
# FIX 5 & 6: CLEAN HELPER + UPDATED QUERIES FOR `app/modules/connected_accounts/repository.py`
# =============================================================================

def _row_to_account_response_reference(row: asyncpg.Record) -> dict[str, Any]:
    """
    Put this helper near `_COLUMNS` in `app/modules/connected_accounts/repository.py`
    and return `ConnectedAccountResponse.model_validate(_row_to_account_response(row))`.

    WHY BETTER THAN `dict(row)` AND BETTER THAN `record_to_dict(row)`?
      - `dict(row)` leaves JSONB `metadata` as a JSON string `'{}'` -> Pydantic CRASH!
      - `record_to_dict(row)` runs `json.loads()` on EVERY string column (risking
        corrupting numeric usernames like `"12345"` into `int`).
      - Parsing ONLY `metadata` explicitly is 100% safe and bug-free!
    """
    data = dict(row)
    raw_meta = data.get("metadata")
    if isinstance(raw_meta, str):
        data["metadata"] = json.loads(raw_meta)
    elif raw_meta is None:
        data["metadata"] = {}
    return data


# In `list_by_org(...)` (line 86 of `connected_accounts/repository.py`):
#     CHANGE:
#         return [ConnectedAccountResponse.model_validate(dict(row)) for row in rows]
#     TO:
#         return [
#             ConnectedAccountResponse.model_validate(_row_to_account_response(row))
#             for row in rows
#         ]
#
# In `set_auth_details(...)` (lines 376–399 of `connected_accounts/repository.py`):
#     ADD `webhook_subscribed_at = NOW(),` to the UPDATE query!
#     Because `oauth_service.py` calls `await client.subscribe_webhooks()` right
#     BEFORE calling `await bridge.store_auth_details(...)`, this accurately
#     records that the account IS subscribed to Meta webhooks:
#
#         UPDATE connected_accounts
#         SET
#             {_TOKEN} = $3,
#             token_expires_at = $4,
#             auth_flow = $5,
#             token_type = $6,
#             external_business_id = $7,
#             granted_permissions = $8,
#             token_issued_at = $9,
#             webhook_subscribed_at = NOW(),
#             updated_at = NOW()
#         WHERE
#             id = $1
#             AND org_id = $2


# =============================================================================
# FIX 7: BEST-EFFORT META UNSUBSCRIBE ON DISCONNECT (`connected_accounts/service.py`)
# =============================================================================
# Replace `disconnect_account` in `app/modules/connected_accounts/service.py`
# with this clean version (and remove unused `datetime`, `Any` imports):

async def disconnect_account_reference(
    org_id: UUID | None,
    account_id: UUID,
):
    """
    Disconnect an organization's connected account.
    For Instagram, attempts a best-effort Meta webhook unsubscribe BEFORE
    locking and wiping local credentials. A Meta API failure must NEVER block
    a user from disconnecting their account locally!
    """
    from app.core.database import get_pool, transaction
    from app.core.enum.platform import Platform, PlatformAccountStatus
    from app.core.exceptions import (
        ConflictException,
        ForbiddenException,
        NotFoundException,
    )
    from app.core.security import TokenEncryptionError, decrypt_token
    from app.integrations.instagram.client import InstagramClient
    from app.integrations.meta.errors import MetaApiError
    from app.integrations.meta.meta_constants import InstagramLoginSetup
    from app.modules.connected_accounts import repository
    from app.modules.connected_accounts.policies import validate_transition

    if org_id is None:
        raise ForbiddenException("You are not associated with an organization")

    # 1. Best-effort external Meta webhook unsubscribe OUTSIDE the DB lock
    #    (never hold a PostgreSQL FOR UPDATE lock while making an external HTTP call!).
    token_ctx = await repository.get_token_context(
        get_pool(),
        org_id=org_id,
        account_id=account_id,
    )
    if token_ctx is not None:
        try:
            client = InstagramClient(
                access_token=decrypt_token(token_ctx["ciphertext"]),
                login_setup=InstagramLoginSetup(token_ctx["auth_flow"]),
                account_id=token_ctx["platform_account_id"],
            )
            await client.unsubscribe_webhooks()
        except (MetaApiError, TokenEncryptionError, ValueError):
            # Log warning in real file (`logger.warning(...)`) and continue!
            pass

    # 2. Atomically lock row, validate transition, and wipe encrypted token locally.
    async with transaction() as conn:
        account = await repository.lock_by_id(
            conn,
            org_id=org_id,
            account_id=account_id,
        )
        if account is None:
            raise NotFoundException("Connected account not found")

        current_status = PlatformAccountStatus(account.status)
        if current_status == PlatformAccountStatus.DISCONNECTED:
            return account

        validate_transition(current_status, PlatformAccountStatus.DISCONNECTED)

        updated = await repository.force_disconnected(
            conn,
            org_id=org_id,
            account_id=account_id,
        )
        if updated is None:
            raise ConflictException("Account could not be disconnected")
        return updated


# =============================================================================
# FIX 8: `app/modules/connected_accounts/token_task.py`
# =============================================================================
# Change lines 19–25 of `app/modules/connected_accounts/token_task.py`:
#     @celery_app.task(
#         name="tokens.expire_overdue",
#         max_retries=0,
#         time_limit=300,
#     )
#     def expire_overdue_tokens() -> int:
#         return run_async(coro=token_service.expire_overdue_tokens())
