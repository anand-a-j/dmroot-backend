"""
ADAPTER to the existing connected_accounts service.

The Instagram OAuth and token flows never call the connected_accounts
service directly; they use these adapter functions.
"""

from __future__ import annotations

from uuid import UUID, uuid4

from app.core.database import get_pool
from app.core.exceptions import NotFoundException
from app.integrations.instagram.oauth import ConnectionGrant
from app.integrations.meta import meta_constants as c
from app.modules.connected_accounts import repository as repo


# for now setuping only for instagram
async def store_connected_account(
    *,
    org_id: UUID,
    connected_by_user_id: UUID,
    grant: ConnectionGrant,
) -> UUID:
    """Create a connected account with basic account details.

    Authentication details are stored separately using store_auth_details.
    """

    db = get_pool()

    account = await repo.insert_connected_account(
        db=db,
        account_id=uuid4(),
        org_id=org_id,
        connected_by_user_id=connected_by_user_id,
        platform=c.PLATFORM_INSTAGRAM,
        platform_account_id=grant.platform_account_id,
        account_name=grant.account_name,
        username=grant.username,
    )

    if account is None:
        raise NotFoundException(message="Failed to save connected Instagram account.")

    return account.id


async def store_auth_details(
    *,
    org_id: UUID,
    account_id: UUID,
    grant: ConnectionGrant,
) -> bool:
    """Save authentication details for an existing connected account."""

    db = get_pool()

    response = await repo.set_auth_details(
        db=db,
        org_id=org_id,
        account_id=account_id,
        access_token_encrypted=grant.access_token,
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
