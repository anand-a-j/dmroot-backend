"""REST API endpoints for organization-scoped captured contacts & leads."""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Query

from app.core.constants import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from app.core.database import get_pool
from app.core.responses import success_response
from app.modules.auth.dependencies import OrgUserDep
from app.modules.contacts import repository as contacts_repo
from app.modules.contacts.schemas import ContactListResponse

router = APIRouter(prefix="/contacts", tags=["contacts"])


@router.get("")
async def list_contacts(
    current_user: OrgUserDep,
    platform: str | None = Query(default=None),
    connected_account_id: UUID | None = Query(default=None),
    has_email: bool | None = Query(default=None),
    limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """List captured contacts (and collected emails) for the authenticated organization."""
    assert current_user.org_id is not None
    items, total = await contacts_repo.list_contacts_by_org(
        get_pool(),
        org_id=current_user.org_id,
        platform=platform,
        connected_account_id=connected_account_id,
        has_email=has_email,
        limit=limit,
        offset=offset,
    )
    return success_response(
        data=ContactListResponse(
            items=items, total=total, limit=limit, offset=offset
        ).model_dump(mode="json"),
        message="Contacts retrieved successfully",
    )
