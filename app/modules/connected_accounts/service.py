import logging
from uuid import UUID

from app.core.database import get_pool, transaction
from app.core.enum.platform import PlatformAccountStatus, Platform
from app.core.exceptions import ConflictException, ForbiddenException, NotFoundException
from app.modules.connected_accounts import repository
from app.modules.connected_accounts.policies import validate_transition
from app.modules.connected_accounts.schema import ConnectedAccountResponse

logger = logging.getLogger(__name__)


async def get_account(
    org_id: UUID | None,
    account_id: UUID,
) -> ConnectedAccountResponse:

    if org_id is None:
        raise ForbiddenException("You are not associated with an organization")

    db = get_pool()

    account = await repository.get_by_id(
        db,
        org_id=org_id,
        account_id=account_id,
    )

    if account is None:
        raise NotFoundException("Connected account not found")

    return account


async def list_accounts(
    org_id: UUID,
    *,
    platform: Platform | None = None,
    include_disconnected: bool = False,
) -> list[ConnectedAccountResponse]:
    return await repository.list_by_org(
        get_pool(),
        org_id=org_id,
        platform=platform.value if platform is not None else None,
        include_disconnected=include_disconnected,
    )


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
