"""
Adapter connecting Instagram OAuth to connected_accounts persistence and EntitlementService.

Enforces `ig.accounts` static quota atomically inside the same PostgreSQL transaction
that inserts or reactivates the connected account row.
"""

from __future__ import annotations

from uuid import UUID, uuid4

from app.core.database import get_pool, transaction
from app.core.enum.platform import PlatformAccountStatus
from app.core.exceptions import ConflictException, NotFoundException
from app.core.security import encrypt_token
from app.integrations.instagram.oauth import ConnectionGrant
from app.integrations.meta import meta_constants as c
from app.modules.connected_accounts import repository as repo
from app.modules.entitlements.service import entitlement_service

FEATURE_IG_ACCOUNTS = "ig.accounts"


async def store_connected_account(
    *,
    org_id: UUID,
    connected_by_user_id: UUID,
    grant: ConnectionGrant,
) -> UUID:
    """
    Atomically enforce `ig.accounts` quota and persist or reconnect an Instagram account.
    """
    encrypted_token = encrypt_token(grant.access_token)

    async with transaction() as conn:
        live_owner = await repo.find_live_owner_org_id(
            conn,
            platform=c.PLATFORM_INSTAGRAM,
            platform_account_id=grant.platform_account_id,
        )
        if live_owner is not None and live_owner != org_id:
            raise ConflictException(
                "This Instagram account is already connected to another organization"
            )

        existing = await repo.lock_for_connect(
            conn,
            org_id=org_id,
            platform=c.PLATFORM_INSTAGRAM,
            platform_account_id=grant.platform_account_id,
        )

        # Reconnecting an already-live (active/expired) account consumes 0 new slots;
        # new connections or reconnecting a disconnected account require 1 slot.
        delta = (
            0
            if existing is not None
            and existing.status is not PlatformAccountStatus.DISCONNECTED
            else 1
        )

        await entitlement_service.enforce_static_limit_in_tx(
            conn,
            org_id=org_id,
            feature_code=FEATURE_IG_ACCOUNTS,
            count_current=lambda tx_conn: repo.count_live_accounts(
                tx_conn,
                org_id=org_id,
                platform=c.PLATFORM_INSTAGRAM,
            ),
            delta=delta,
        )

        if existing is not None:
            account = await repo.reactivate_connected_account(
                conn,
                org_id=org_id,
                account_id=existing.id,
                connected_by_user_id=connected_by_user_id,
                account_name=grant.account_name,
                username=grant.username,
                access_token_encrypted=encrypted_token,
                token_expires_at=grant.expires_at,
                auth_flow=grant.login_setup.value,
                token_type=grant.token_type,
                business_id=grant.business_id,
                permissions=list(grant.grandted_permissions),
                issued_at=grant.issued_at,
            )
        else:
            account = await repo.insert_connected_account(
                conn,
                account_id=uuid4(),
                org_id=org_id,
                connected_by_user_id=connected_by_user_id,
                platform=c.PLATFORM_INSTAGRAM,
                platform_account_id=grant.platform_account_id,
                account_name=grant.account_name,
                username=grant.username,
                access_token_encrypted=encrypted_token,
                token_expires_at=grant.expires_at,
                auth_flow=grant.login_setup.value,
                token_type=grant.token_type,
                business_id=grant.business_id,
                permissions=list(grant.grandted_permissions),
                issued_at=grant.issued_at,
            )

        if account is None:
            raise NotFoundException(
                message="Failed to save connected Instagram account."
            )

        return account.id


async def store_auth_details(
    *,
    org_id: UUID,
    account_id: UUID,
    grant: ConnectionGrant,
) -> bool:
    """Save encrypted authentication details for an existing connected account."""
    db = get_pool()
    encrypted_token = encrypt_token(grant.access_token)

    response = await repo.set_auth_details(
        db=db,
        org_id=org_id,
        account_id=account_id,
        access_token_encrypted=encrypted_token,
        token_expires_at=grant.expires_at,
        auth_flow=grant.login_setup.value,
        token_type=grant.token_type,
        business_id=grant.business_id,
        permissions=list(grant.grandted_permissions),
        issued_at=grant.issued_at,
    )

    if not response:
        raise NotFoundException(
            message="Instagram account not found or authentication details could not be saved."
        )

    return True
