from uuid import UUID

from fastapi import APIRouter, Query

from app.core.enum.platform import Platform
from app.core.responses import success_response
from app.modules.auth.dependencies import AdminUserDep, OrgUserDep
from app.modules.connected_accounts import service

router = APIRouter(
    prefix="/connected-accounts",
    tags=["connected-accounts"],
)


@router.get("")
async def list_connected_accounts(
    current_user: OrgUserDep,
    platform: Platform | None = Query(default=None),
    include_disconnected: bool = Query(default=False),
) -> dict:
    """List connected accounts belonging to the authenticated user's organization."""
    assert current_user.org_id is not None
    accounts = await service.list_accounts(
        org_id=current_user.org_id,
        platform=platform,
        include_disconnected=include_disconnected,
    )
    return success_response(
        data=[acc.model_dump(mode="json") for acc in accounts],
        message="Connected accounts retrieved successfully",
    )


@router.get("/{account_id}")
async def get_connected_account(
    account_id: UUID,
    current_user: OrgUserDep,
) -> dict:
    """Retrieve one connected account scoped to the caller's organization."""
    assert current_user.org_id is not None
    result = await service.get_account(
        account_id=account_id,
        org_id=current_user.org_id,
    )
    return success_response(
        data=result.model_dump(mode="json"),
        message="Connected account retrieved successfully",
    )


@router.post("/{account_id}/disconnect")
async def disconnect_connected_account(
    account_id: UUID,
    current_user: AdminUserDep,
) -> dict:
    """Disconnect a connected account and wipe its encrypted token (org admin only)."""
    assert current_user.org_id is not None
    result = await service.disconnect_account(
        org_id=current_user.org_id,
        account_id=account_id,
    )
    return success_response(
        data=result.model_dump(mode="json"),
        message="Account disconnected successfully",
    )