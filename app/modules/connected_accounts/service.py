import logging
from datetime import datetime
from typing import Any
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


async def disconnect_account(
    org_id: UUID | None,
    account_id: UUID,
) -> ConnectedAccountResponse:
    """Disconnect account and remove its stored token."""

    if org_id is None:
        raise ForbiddenException("You are not associated with an organization")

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

        validate_transition(
            current_status,
            PlatformAccountStatus.DISCONNECTED,
        )

        updated = await repository.force_disconnected(
            conn,
            org_id=org_id,
            account_id=account_id,
        )

        if updated is None:
            raise ConflictException("Account could not be disconnected")

        return updated
