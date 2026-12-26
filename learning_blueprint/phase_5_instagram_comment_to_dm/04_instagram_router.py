"""
===============================================================================
LEARNING BLUEPRINT — PHASE 5, STEP 4
===============================================================================
WHERE TO ADD:
    app/modules/instagram/router.py

WHAT THIS CODE DOES:
    Exposes Instagram-specific resource endpoints:
      - GET /api/v1/connected-accounts/instagram/{account_id}/media

WHY IT EXISTS:
    Section 15: Platform-specific resources live in their platform module
    (`app/modules/instagram/router.py`), separate from the shared automation
    endpoints (`/api/v1/automations/*`).

ROUTE ORDERING NOTE IN `app/api/v1/router.py`:
    Mount `instagram_router` RIGHT AFTER `instagram_oauth_router` and BEFORE
    `connected_accounts_router` (so `/connected-accounts/instagram/...` always
    matches statically before `/connected-accounts/{account_id}`!).
===============================================================================
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Query

from app.core.responses import success_response
from app.modules.auth.dependencies import OrgUserDep
from app.modules.instagram import media_service

router = APIRouter(
    prefix="/connected-accounts/instagram",
    tags=["instagram"],
)


@router.get("/{account_id}/media")
async def list_instagram_media(
    account_id: UUID,
    current_user: OrgUserDep,
    limit: int = Query(default=25, ge=1, le=50),
    after: str | None = Query(default=None, max_length=500),
    refresh: bool = Query(default=False),
) -> dict:
    """List posts and reels for a connected Instagram account owned by the caller's org."""
    assert current_user.org_id is not None
    result = await media_service.list_account_media(
        org_id=current_user.org_id,
        account_id=account_id,
        limit=limit,
        after=after,
        bypass_cache=refresh,
    )
    return success_response(
        data=result.model_dump(mode="json"),
        message="Instagram media retrieved successfully",
    )
