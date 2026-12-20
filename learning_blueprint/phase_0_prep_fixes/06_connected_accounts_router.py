"""
===============================================================================
LEARNING BLUEPRINT — PHASE 0, STEP 6
===============================================================================
WHERE TO ADD / UPDATE:
    1. app/modules/connected_accounts/router.py   (replace commented-out code)
    2. app/modules/connected_accounts/repository.py (add `list_by_org()` below)
    3. app/modules/connected_accounts/service.py    (add `list_accounts()` below)

WHAT THIS CODE DOES:
    Exposes organization-scoped endpoints for connected social accounts:
      - GET  /api/v1/connected-accounts             (list accounts, optional ?platform=instagram)
      - GET  /api/v1/connected-accounts/{id}        (inspect one connected account)
      - POST /api/v1/connected-accounts/{id}/disconnect  (admin-only disconnect)

WHY IT EXISTS & BUGS FIXED:
    1. Frontend needs `GET /api/v1/connected-accounts?platform=instagram` so users
       can pick which connected Instagram account an automation belongs to
       (multi-account support is mandatory — never assume 1 account per org!).
    2. Removed `response_model=ConnectedAccountResponse` from `GET /{account_id}`:
       DMRoot uses `success_response(...)` envelopes (`{"success", "message", "data"}`),
       so declaring `response_model=ConnectedAccountResponse` would raise a FastAPI
       ResponseValidationError at runtime!
    3. Changed `disconnect` from `CurrentUserDep` to `AdminUserDep` so regular
       team members cannot disconnect an organization's Instagram account.
    4. Uses `OrgUserDep` on read endpoints so `current_user.org_id` is guaranteed non-None.

-------------------------------------------------------------------------------
ADD THESE TWO SMALL HELPERS FIRST:

A) In `app/modules/connected_accounts/repository.py`:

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
        f'''
        SELECT {_COLUMNS}
        FROM connected_accounts
        WHERE {where_sql}
        ORDER BY created_at DESC
        ''',
        *params,
    )
    return [ConnectedAccountResponse.model_validate(dict(row)) for row in rows]
    # NOTE: Using `dict(row)` (NOT `record_to_dict`) avoids parsing numeric
    # `platform_account_id` strings into ints! Parse `metadata` safely if string:
    # if isinstance(d.get("metadata"), str): d["metadata"] = json.loads(d["metadata"])

B) In `app/modules/connected_accounts/service.py`:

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
===============================================================================
"""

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
