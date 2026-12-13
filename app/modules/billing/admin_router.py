"""
Internal superadmin-only billing endpoints.

Kept strictly separate from public/tenant billing routers.
Prefix: /api/v1/internal/admin/billing
"""

from __future__ import annotations

from fastapi import APIRouter

from app.core.responses import success_response
from app.modules.auth.dependencies import PlatformAdminDep
from app.modules.billing.schemas import AdminBillingAssignRequest
from app.modules.billing.service import billing_service

router = APIRouter(
    prefix="/internal/admin/billing",
    tags=["internal-admin-billing"],
)


@router.post("/assign")
async def admin_assign_billing(
    payload: AdminBillingAssignRequest,
    platform_admin: PlatformAdminDep,
) -> dict:
    """Assign manual/hidden plans, extend periods, or manage entitlement overrides."""
    result = await billing_service.admin_assign(
        actor_user_id=platform_admin.id,
        payload=payload,
    )
    return success_response(
        data=result.model_dump(mode="json"),
        message="Manual billing action completed",
    )
