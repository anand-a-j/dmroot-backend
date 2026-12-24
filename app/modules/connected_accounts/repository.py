"""
Raw SQL repository for connected_accounts.

Responsibilities:
- Core connected account CRUD and lifecycle operations.
- Meta / Instagram authentication metadata.
- Encrypted access-token retrieval and rotation.
- Token refresh scheduling queries.
- Meta deauthorization and data-deletion callbacks.

Rules:
- Tenant-scoped operations must filter by org_id.
- Cross-tenant operations are restricted to system jobs and Meta callbacks.
- Normal account queries must never return access_token_encrypted.
- get_encrypted_token() and get_token_context() are the only functions
  that retrieve encrypted token ciphertext.
- Functions receive DBExecutor; the service owns transactions.
- All query values use parameterized SQL.
- SQL formatting is restricted to module-level constants.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import asyncpg

from app.core.database import DBExecutor
from app.core.mappers import record_to_dict
from app.integrations.meta import meta_constants as c
from app.modules.connected_accounts.schema import ConnectedAccountResponse

# Columns safe for normal account responses.
# Never add access_token_encrypted to this constant.
_COLUMNS = """
    id,
    org_id,
    connected_by_user_id,
    platform,
    platform_account_id,
    account_name,
    username,
    token_expires_at,
    status,
    disconnected_at,
    metadata,
    created_at,
    updated_at
"""

# Encrypted token column.
# This is a trusted module constant, never user input.
_TOKEN = "access_token_encrypted"


async def list_by_org(
    db: DBExecutor,
    *,
    org_id: UUID,
    platform: str | None = None,
    include_disconnected: bool = False,
) -> list[ConnectedAccountResponse]:
    conditions = ["org_id = $1"]
    params: list[Any] = [org_id]

    if platform is not None:
        params.append(platform)
        conditions.append(f"platform = ${len(params)}")

    if not include_disconnected:
        conditions.append("status <> 'disconnected'")

    where_sql = " AND ".join(conditions)
    rows = await db.fetch(
        f"""
        SELECT {_COLUMNS}
        FROM connected_accounts
        WHERE {where_sql}
        ORDER BY created_at DESC
        """,
        *params,
    )
    return [ConnectedAccountResponse.model_validate(dict(row)) for row in rows]


# CORE CONNECTED ACCOUNT OPERATIONS
async def get_by_id(
    db: DBExecutor,
    org_id: UUID,
    account_id: UUID,
) -> ConnectedAccountResponse | None:
    """
    PURPOSE:
        Retrieve a connected account by its internal ID.

    USED FOR:
        Getting account details for authenticated organization members.

    HANDLES:
        - Account lookup.
        - Organization-level tenant isolation.
        - Safe response mapping without exposing token ciphertext.
    """
    row = await db.fetchrow(
        f"""
        SELECT {_COLUMNS}
        FROM connected_accounts
        WHERE id = $1
          AND org_id = $2
        """,
        account_id,
        org_id,
    )

    if row is None:
        return None

    return ConnectedAccountResponse.model_validate(record_to_dict(row))


async def lock_by_id(
    db: DBExecutor,
    org_id: UUID,
    account_id: UUID,
) -> ConnectedAccountResponse | None:
    """
    PURPOSE:
        Retrieve and lock a connected account row.

    USED FOR:
        Account lifecycle operations that must prevent concurrent updates.

    HANDLES:
        - Tenant-scoped account lookup.
        - PostgreSQL row-level locking using FOR UPDATE.
        - Safe account response mapping.

    NOTE:
        Must be called inside a database transaction.
    """
    row = await db.fetchrow(
        f"""
        SELECT {_COLUMNS}
        FROM connected_accounts
        WHERE id = $1
          AND org_id = $2
        FOR UPDATE
        """,
        account_id,
        org_id,
    )

    if row is None:
        return None

    return ConnectedAccountResponse.model_validate(record_to_dict(row))


async def lock_for_connect(
    db: DBExecutor,
    org_id: UUID,
    platform: str,
    platform_account_id: str,
) -> ConnectedAccountResponse | None:
    """
    PURPOSE:
        Find and lock an existing connected account for an external platform
        account belonging to the given organization.

    USED FOR:
        OAuth account connection and reconnection workflows.

    HANDLES:
        - Matching by organization, platform and external account ID.
        - Includes accounts with any status.
        - Locks the matching row to prevent concurrent modifications.

    NOTE:
        Must be called inside a database transaction.
    """
    row = await db.fetchrow(
        f"""
        SELECT {_COLUMNS}
        FROM connected_accounts
        WHERE org_id = $1
          AND platform = $2
          AND platform_account_id = $3
        ORDER BY created_at
        LIMIT 1
        FOR UPDATE
        """,
        org_id,
        platform,
        platform_account_id,
    )

    if row is None:
        return None

    return ConnectedAccountResponse.model_validate(record_to_dict(row))


async def find_live_owner_org_id(
    db: DBExecutor,
    platform: str,
    platform_account_id: str,
) -> UUID | None:
    """
    PURPOSE:
        Find the organization that currently owns an external platform account.

    USED FOR:
        Detecting whether another organization has already connected the
        same Instagram or other platform account.

    HANDLES:
        - Cross-tenant ownership lookup.
        - Ignores disconnected accounts.
        - Returns only the organization ID.

    SECURITY:
        This function must only be used for ownership conflict detection.
        Never expose cross-tenant account information to API clients.
    """
    return await db.fetchval(
        """
        SELECT org_id
        FROM connected_accounts
        WHERE platform = $1
          AND platform_account_id = $2
          AND status <> 'disconnected'
        LIMIT 1
        """,
        platform,
        platform_account_id,
    )


async def count_live_accounts(
    db: DBExecutor,
    *,
    org_id: UUID,
    platform: str,
) -> int:
    """Count non-disconnected connected accounts for an organization and platform."""
    val = await db.fetchval(
        """
        SELECT COUNT(*)
        FROM connected_accounts
        WHERE org_id = $1
          AND platform = $2
          AND status <> 'disconnected'
        """,
        org_id,
        platform,
    )
    return int(val or 0)


async def insert_connected_account(
    db: DBExecutor,
    *,
    account_id: UUID,
    org_id: UUID,
    connected_by_user_id: UUID | None,
    platform: str,
    platform_account_id: str,
    account_name: str | None,
    username: str | None,
    access_token_encrypted: str,
    token_expires_at: datetime | None = None,
    auth_flow: str = "instagram_login",
    token_type: str = "instagram_user",
    business_id: str | None = None,
    permissions: list[str] | None = None,
    issued_at: datetime | None = None,
    metadata: dict[str, Any] | None = None,
) -> ConnectedAccountResponse | None:
    """
    Create a connected platform account with encrypted authentication details.
    Satisfies connected_accounts_state_check atomically in a single INSERT.
    """

    row = await db.fetchrow(
        f"""
        INSERT INTO connected_accounts (
            id,
            org_id,
            connected_by_user_id,
            platform,
            platform_account_id,
            account_name,
            username,
            {_TOKEN},
            token_expires_at,
            auth_flow,
            token_type,
            external_business_id,
            granted_permissions,
            token_issued_at,
            status,
            metadata
        )
        VALUES (
            $1, $2, $3, $4, $5, $6, $7, $8, $9,
            $10, $11, $12, $13, $14, 'active', $15::jsonb
        )
        RETURNING {_COLUMNS}
        """,
        account_id,
        org_id,
        connected_by_user_id,
        platform,
        platform_account_id,
        account_name,
        username,
        access_token_encrypted,
        token_expires_at,
        auth_flow,
        token_type,
        business_id,
        permissions or [],
        issued_at,
        json.dumps(metadata or {}),
    )

    if row is None:
        return None

    return ConnectedAccountResponse.model_validate(record_to_dict(row))


async def reactivate_connected_account(
    db: DBExecutor,
    *,
    org_id: UUID,
    account_id: UUID,
    connected_by_user_id: UUID | None,
    account_name: str | None,
    username: str | None,
    access_token_encrypted: str,
    token_expires_at: datetime | None,
    auth_flow: str,
    token_type: str,
    business_id: str | None,
    permissions: list[str],
    issued_at: datetime | None,
) -> ConnectedAccountResponse | None:
    """Reconnect an existing organization account row atomically."""
    row = await db.fetchrow(
        f"""
        UPDATE connected_accounts
        SET connected_by_user_id = $3,
            account_name = $4,
            username = $5,
            {_TOKEN} = $6,
            token_expires_at = $7,
            auth_flow = $8,
            token_type = $9,
            external_business_id = $10,
            granted_permissions = $11,
            token_issued_at = $12,
            status = 'active',
            disconnected_at = NULL,
            updated_at = NOW()
        WHERE id = $1
          AND org_id = $2
        RETURNING {_COLUMNS}
        """,
        account_id,
        org_id,
        connected_by_user_id,
        account_name,
        username,
        access_token_encrypted,
        token_expires_at,
        auth_flow,
        token_type,
        business_id,
        permissions,
        issued_at,
    )
    if row is None:
        return None
    return ConnectedAccountResponse.model_validate(record_to_dict(row))


async def set_auth_details(
    db: DBExecutor,
    *,
    org_id: UUID,
    account_id: UUID,
    access_token_encrypted: str,
    token_expires_at: datetime | None,
    auth_flow: str,
    token_type: str,
    business_id: str | None,
    permissions: list[str],
    issued_at: datetime,
) -> bool:
    """
    Save authentication details for an existing connected account.

    Stores encrypted access token ciphertext only.
    """

    result = await db.execute(
        f"""
        UPDATE connected_accounts
        SET
            {_TOKEN} = $3,
            token_expires_at = $4,
            auth_flow = $5,
            token_type = $6,
            external_business_id = $7,
            granted_permissions = $8,
            token_issued_at = $9,
            updated_at = NOW()
        WHERE
            id = $1
            AND org_id = $2
        """,
        account_id,
        org_id,
        access_token_encrypted,
        token_expires_at,
        auth_flow,
        token_type,
        business_id,
        permissions,
        issued_at,
    )

    return result != "UPDATE 0"


# async def insert(
#     db: DBExecutor,
#     *,
#     account_id: UUID,
#     org_id: UUID,
#     connected_by_user_id: UUID | None,
#     platform: str,
#     platform_account_id: str,
#     account_name: str | None,
#     username: str | None,
#     access_token_encrypted: str,
#     token_expires_at: datetime | None,
#     metadata: dict[str, Any],
#     auth_flow: str,
#     token_type: str,
#     business_id: str | None,
#     permissions: list[str],
#     issued_at: datetime,
# ) -> ConnectedAccountResponse | None:
#     """
#     PURPOSE:
#         Create a connected platform account with its authentication details.

#     USED FOR:
#         Connecting Instagram accounts after successful OAuth authentication.

#     HANDLES:
#         - Account ownership and platform information.
#         - Encrypted access token and expiration.
#         - Meta authentication flow and token type.
#         - External business ID.
#         - Granted permissions.
#         - Token issuance timestamp.
#         - Webhook subscription timestamp.
#         - Additional platform metadata.

#     SECURITY:
#         Stores encrypted token ciphertext only.
#         Never returns access_token_encrypted.
#     """
#     row = await db.fetchrow(
#         f"""
#         INSERT INTO connected_accounts (
#             id,
#             org_id,
#             connected_by_user_id,
#             platform,
#             platform_account_id,
#             account_name,
#             username,
#             {_TOKEN},
#             token_expires_at,
#             status,
#             metadata,
#             auth_flow,
#             token_type,
#             external_business_id,
#             granted_permissions,
#             token_issued_at,
#             webhook_subscribed_at
#         )
#         VALUES (
#             $1, $2, $3, $4, $5, $6, $7, $8, $9,
#             'active', $10::jsonb, $11, $12, $13, $14, $15, NOW()
#         )
#         RETURNING {_COLUMNS}
#         """,
#         account_id,
#         org_id,
#         connected_by_user_id,
#         platform,
#         platform_account_id,
#         account_name,
#         username,
#         access_token_encrypted,
#         token_expires_at,
#         json.dumps(metadata),
#         auth_flow,
#         token_type,
#         business_id,
#         permissions,
#         issued_at,
#     )

#     if row is None:
#         return None

#     return ConnectedAccountResponse.model_validate(record_to_dict(row))


async def force_disconnected(
    db: DBExecutor,
    org_id: UUID,
    account_id: UUID,
) -> ConnectedAccountResponse | None:
    """
    PURPOSE:
        Disconnect a connected platform account.

    USED FOR:
        - User-initiated account disconnection.
        - Cleaning up partially completed connection workflows.

    HANDLES:
        - Changes account status to disconnected.
        - Removes encrypted access token.
        - Clears token expiration.
        - Records disconnection timestamp.
        - Clears webhook subscription timestamp.
        - Returns the updated account.

    RETURNS:
        ConnectedAccountResponse if successfully disconnected.
        None if account does not exist, belongs to another organization,
        or is already disconnected.

    SECURITY:
        Tenant-scoped operation.
        Encrypted token is permanently removed from the account row.
    """
    row = await db.fetchrow(
        f"""
        UPDATE connected_accounts
        SET status = 'disconnected',
            {_TOKEN} = NULL,
            token_expires_at = NULL,
            disconnected_at = NOW(),
            webhook_subscribed_at = NULL
        WHERE id = $1
          AND org_id = $2
          AND status <> 'disconnected'
        RETURNING {_COLUMNS}
        """,
        account_id,
        org_id,
    )

    if row is None:
        return None

    return ConnectedAccountResponse.model_validate(record_to_dict(row))


async def get_encrypted_token(
    db: DBExecutor,
    org_id: UUID,
    account_id: UUID,
) -> str | None:
    """
    PURPOSE:
        Retrieve the encrypted access-token ciphertext.

    USED FOR:
        Internal operations requiring a platform access token.

    HANDLES:
        - Tenant-scoped token retrieval.
        - Only returns tokens belonging to active accounts.

    SECURITY:
        INTERNAL ONLY.
        Decrypt briefly in memory.
        Never log, cache, enqueue or return the decrypted token.
    """
    return await db.fetchval(
        f"""
        SELECT {_TOKEN}
        FROM connected_accounts
        WHERE id = $1
          AND org_id = $2
          AND status = 'active'
          AND {_TOKEN} IS NOT NULL
        """,
        account_id,
        org_id,
    )


# META / INSTAGRAM AUTHENTICATION OPERATIONS
async def get_token_context(
    db: DBExecutor,
    *,
    org_id: UUID,
    account_id: UUID,
) -> Any | None:
    """
    PURPOSE:
        Retrieve encrypted token and Meta authentication context together.

    USED FOR:
        Disconnect workflows that need the token to unsubscribe an account
        from Meta webhooks before removing local credentials.

    HANDLES:
        - Account ID.
        - External platform account ID.
        - Authentication flow.
        - Encrypted token ciphertext.

    SECURITY:
        INTERNAL ONLY.
        Returned ciphertext must never be exposed or logged.
        Only active accounts with a stored token are returned.
    """
    return await db.fetchrow(
        f"""
        SELECT
            id,
            platform_account_id,
            auth_flow,
            {_TOKEN} AS ciphertext
        FROM connected_accounts
        WHERE id = $1
          AND org_id = $2
          AND status = 'active'
          AND {_TOKEN} IS NOT NULL
        """,
        account_id,
        org_id,
    )


# TOKEN MAINTENANCE / BACKGROUND JOB OPERATIONS
async def list_due_for_refresh(
    db: DBExecutor,
    *,
    lead: timedelta,
    min_age: timedelta,
    limit: int,
) -> list[Any]:
    """Instagram Login tokens that expire soon and are old enough to refresh."""
    return await db.fetch(
        f"""
        SELECT id, org_id, platform_account_id, {_TOKEN} AS ciphertext
          FROM connected_accounts
         WHERE platform = $1
           AND status = 'active'
           AND auth_flow = 'instagram_login'
           AND {_TOKEN} IS NOT NULL
           AND token_expires_at IS NOT NULL
           AND token_expires_at < now() + $2::interval
           AND COALESCE(token_issued_at, '-infinity'::timestamptz) < now() - $3::interval
         ORDER BY token_expires_at
         LIMIT $4
        """,
        c.PLATFORM_INSTAGRAM,
        lead,
        min_age,
        limit,
    )


async def list_overdue(
    db: DBExecutor,
    *,
    limit: int,
) -> list[Any]:
    """
    PURPOSE:
        Find active Instagram accounts whose access tokens have expired.

    USED FOR:
        Scheduled account maintenance and expiration handling.

    HANDLES:
        - Checks all Instagram authentication flows.
        - Finds tokens with expiration timestamps in the past.
        - Returns account ID and organization ID only.

    SECURITY:
        Cross-tenant system-job query.
        Does not return token ciphertext.
    """
    return await db.fetch(
        """
        SELECT
            id,
            org_id
        FROM connected_accounts
        WHERE platform = $1
          AND status = 'active'
          AND token_expires_at IS NOT NULL
          AND token_expires_at < NOW()
        ORDER BY token_expires_at
        LIMIT $2
        """,
        c.PLATFORM_INSTAGRAM,
        limit,
    )


async def update_token(
    db: DBExecutor,
    *,
    org_id: UUID,
    account_id: UUID,
    ciphertext: str,
    expires_at: datetime | None,
    issued_at: datetime,
) -> bool:
    """
    PURPOSE:
        Replace an existing encrypted access token with a refreshed token.

    USED FOR:
        Instagram long-lived access-token refresh workflow.

    HANDLES:
        - Stores new encrypted ciphertext.
        - Updates token expiration.
        - Updates token issuance timestamp.
        - Only updates active accounts.

    SECURITY:
        Accepts encrypted ciphertext only, never a plaintext access token.
        Uses organization ownership to prevent cross-tenant updates.
    """
    row = await db.fetchrow(
        f"""
        UPDATE connected_accounts
        SET {_TOKEN} = $3,
            token_expires_at = $4,
            token_issued_at = $5
        WHERE id = $1
          AND org_id = $2
          AND status = 'active'
        RETURNING id
        """,
        account_id,
        org_id,
        ciphertext,
        expires_at,
        issued_at,
    )

    return row is not None


async def mark_expired(
    db: DBExecutor,
    org_id: UUID,
    account_id: UUID,
) -> ConnectedAccountResponse | None:
    """active -> expired. Returns None if the row is not currently active."""
    row = await db.fetchrow(
        f"""
        UPDATE connected_accounts
        SET status = 'expired'
        WHERE id = $1 AND org_id = $2 AND status = 'active'
        RETURNING {_COLUMNS}
        """,
        account_id,
        org_id,
    )
    if row is None:
        return None

    return ConnectedAccountResponse.model_validate(record_to_dict(row))


# META WEBHOOK / DEAUTHORIZATION CALLBACK OPERATIONS
async def deauthorize_by_platform_account(
    db: DBExecutor,
    *,
    platform: str,
    platform_account_id: str,
    scrub_profile: bool,
) -> list[Any]:
    """
    PURPOSE:
        Disconnect an account when Meta sends a deauthorization or
        data-deletion callback.

    USED FOR:
        Meta deauthorization webhook and user data-deletion workflows.

    HANDLES:
        - Finds the account using its external platform account ID.
        - Marks it disconnected.
        - Removes encrypted token.
        - Records disconnection timestamp.
        - Clears webhook subscription timestamp.
        - Optionally removes account name and username.
        - Returns affected account IDs and organization IDs.

    SECURITY:
        Cross-tenant by design.
        Meta callbacks identify external platform accounts, not organizations.
        Must only be called after validating the Meta callback.
    """
    return await db.fetch(
        f"""
        UPDATE connected_accounts
        SET status = 'disconnected',
            {_TOKEN} = NULL,
            token_expires_at = NULL,
            disconnected_at = COALESCE(disconnected_at, NOW()),
            webhook_subscribed_at = NULL,
            username = CASE
                WHEN $3 THEN NULL
                ELSE username
            END,
            account_name = CASE
                WHEN $3 THEN NULL
                ELSE account_name
            END
        WHERE platform = $1
          AND platform_account_id = $2
          AND status <> 'disconnected'
        RETURNING id, org_id
        """,
        platform,
        platform_account_id,
        scrub_profile,
    )


async def get_capability_context(
    db: DBExecutor,
    *,
    org_id: UUID,
    account_id: UUID,
) -> asyncpg.Record | None:
    """
    Load account connection metadata needed for platform policy & capability
    checks. Never selects access_token_encrypted.
    """
    return await db.fetchrow(
        """
        SELECT
            id,
            org_id,
            platform,
            platform_account_id,
            status,
            auth_flow,
            token_type,
            token_expires_at,
            granted_permissions,
            webhook_subscribed_at
        FROM connected_accounts
        WHERE id = $1
          AND org_id = $2
        """,
        account_id,
        org_id,
    )


# TODO: Remove code later
# """
# Raw SQL for connected_accounts.

# Rules:
# - Every query filters by org_id (tenant isolation).
# - All queries use _COLUMNS, which never includes access_token_encrypted.
#   The only function that returns the token ciphertext is get_encrypted_token().
# - Functions take a connection; the service owns transactions.
# - f-strings only inject the constant _COLUMNS. All values are $n parameters.
# """

# import json
# from datetime import datetime
# from typing import Any
# from uuid import UUID

# from app.core.database import DBExecutor
# from app.core.mappers import record_to_dict
# from app.modules.connected_accounts.schema import ConnectedAccountResponse

# _COLUMNS = """
#     id, org_id, connected_by_user_id, platform, platform_account_id,
#     account_name, username, token_expires_at, status, disconnected_at,
#     metadata, created_at, updated_at
# """


# async def get_by_id(
#     db: DBExecutor,
#     org_id: UUID,
#     account_id: UUID,
# ) -> ConnectedAccountResponse | None:
#     row = await db.fetchrow(
#         f"""
#         SELECT {_COLUMNS}
#         FROM connected_accounts
#         WHERE id = $1 AND org_id = $2
#         """,
#         account_id,
#         org_id,
#     )

#     if row is None:
#         return None

#     return ConnectedAccountResponse.model_validate(record_to_dict(row))


# async def lock_by_id(
#     db: DBExecutor,
#     org_id: UUID,
#     account_id: UUID,
# ) -> ConnectedAccountResponse | None:
#     """Fetch and lock the account row inside a transaction."""

#     row = await db.fetchrow(
#         f"""
#         SELECT {_COLUMNS}
#         FROM connected_accounts
#         WHERE id = $1 AND org_id = $2
#         FOR UPDATE
#         """,
#         account_id,
#         org_id,
#     )

#     if row is None:
#         return None

#     return ConnectedAccountResponse.model_validate(record_to_dict(row))


# async def lock_for_connect(
#     db: DBExecutor,
#     organization_id: UUID,
#     platform: str,
#     platform_account_id: str,
# ) -> ConnectedAccountResponse | None:
#     """This organization's existing row (any status) for an external account, locked."""
#     row = await db.fetchrow(
#         f"""
#         SELECT {_COLUMNS}
#         FROM connected_accounts
#         WHERE organization_id = $1
#           AND platform = $2
#           AND platform_account_id = $3
#         ORDER BY created_at
#         LIMIT 1
#         FOR UPDATE
#         """,
#         organization_id,
#         platform,
#         platform_account_id,
#     )
#     return ConnectedAccountResponse.model_validate(record_to_dict(row))


# async def find_live_owner_org_id(
#     db: DBExecutor,
#     platform: str,
#     platform_account_id: str,
# ) -> UUID | None:
#     """Organization that currently holds this external account (active or expired).

#     Deliberately cross-tenant: used only to detect a conflict, returns the ID only.
#     """
#     return await db.fetchval(
#         """
#         SELECT organization_id
#         FROM connected_accounts
#         WHERE platform = $1
#           AND platform_account_id = $2
#           AND status <> 'disconnected'
#         """,
#         platform,
#         platform_account_id,
#     )


# async def insert(
#     db: DBExecutor,
#     *,
#     account_id: UUID,
#     organization_id: UUID,
#     connected_by_user_id: UUID | None,
#     platform: str,
#     platform_account_id: str,
#     account_name: str | None,
#     username: str | None,
#     access_token_encrypted: str,
#     token_expires_at: datetime | None,
#     metadata: dict[str, Any],
# ) -> ConnectedAccountResponse | None:
#     row = await db.fetchrow(
#         f"""
#         INSERT INTO connected_accounts (
#             id, organization_id, connected_by_user_id, platform,
#             platform_account_id, account_name, username,
#             access_token_encrypted, token_expires_at, status, metadata
#         )
#         VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, 'active', $10::text::jsonb)
#         RETURNING {_COLUMNS}
#         """,
#         account_id,
#         organization_id,
#         connected_by_user_id,
#         platform,
#         platform_account_id,
#         account_name,
#         username,
#         access_token_encrypted,
#         token_expires_at,
#         json.dumps(metadata),
#     )
#     if row is None:
#         return None

#     return ConnectedAccountResponse.model_validate(record_to_dict(row))


# async def mark_expired(
#     db: DBExecutor,
#     org_id: UUID,
#     account_id: UUID,
# ) -> ConnectedAccountResponse | None:
#     """active -> expired. Returns None if the row is not currently active."""
#     row = await db.fetchrow(
#         f"""
#         UPDATE connected_accounts
#         SET status = 'expired'
#         WHERE id = $1 AND org_id = $2 AND status = 'active'
#         RETURNING {_COLUMNS},
#         """,
#         account_id,
#         org_id,
#     )
#     if row is None:
#         return None

#     return ConnectedAccountResponse.model_validate(record_to_dict(row))


# async def mark_disconnected(
#     db: DBExecutor,
#     org_id: UUID,
#     account_id: UUID,
# ) -> ConnectedAccountResponse | None:
#     """Disconnect account and return the updated account."""

#     row = await db.fetchrow(
#         f"""
#         UPDATE connected_accounts
#         SET status = 'disconnected',
#             access_token_encrypted = NULL,
#             token_expires_at = NULL,
#             disconnected_at = NOW()
#         WHERE id = $1
#           AND org_id = $2
#           AND status <> 'disconnected'
#         RETURNING {_COLUMNS}
#         """,
#         account_id,
#         org_id,
#     )

#     if row is None:
#         return None

#     return ConnectedAccountResponse.model_validate(record_to_dict(row))


# async def get_encrypted_token(
#     db: DBExecutor,
#     org_id: UUID,
#     account_id: UUID,
# ) -> str | None:
#     """INTERNAL. The only function that reads the token ciphertext.

#     Active accounts only. Callers must decrypt briefly in memory and never
#     log, cache, enqueue or return the result.
#     """
#     return await db.fetchval(
#         """
#         SELECT access_token_encrypted
#         FROM connected_accounts
#         WHERE id = $1 AND org_id = $2 AND status = 'active'
#         """,
#         account_id,
#         org_id,
#     )
