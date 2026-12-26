"""
===============================================================================
LEARNING BLUEPRINT — PHASE 4, STEP 7
===============================================================================
WHERE TO ADD / APPEND:
    Part A -> Append the 3 service functions to `app/modules/automations/service.py`
    Part B -> Append the 3 routes to `app/modules/automations/router.py`

WHAT THIS CODE DOES:
    Exposes customer-facing Execution History & Analytics endpoints:
      - GET /api/v1/automations/{automation_id}/executions
      - GET /api/v1/automations/{automation_id}/executions/{execution_id}
      - GET /api/v1/automations/{automation_id}/analytics

WHY IT EXISTS:
    Section 19 requires customers to see total / succeeded / failed / skipped /
    pending counts plus per-step results and sanitized error reasons—strictly
    tenant-isolated so Org B can never inspect Org A's executions!
===============================================================================
"""

from __future__ import annotations

from uuid import UUID

from fastapi import Query

from app.core.constants import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from app.core.database import get_pool
from app.core.exceptions import NotFoundException
from app.core.responses import success_response
from app.modules.auth.dependencies import OrgUserDep
from app.modules.automations import execution_repository as exec_repo
from app.modules.automations import repository as repo
from app.modules.automations.enums import ExecutionStatus
from app.modules.automations.execution_schemas import (
    AutomationAnalyticsResponse,
    ExecutionDetailResponse,
    ExecutionListResponse,
)

# =============================================================================
# PART A — Append these 3 functions to `app/modules/automations/service.py`
# =============================================================================


async def list_automation_executions(
    *,
    org_id: UUID,
    automation_id: UUID,
    status: ExecutionStatus | None = None,
    limit: int = 20,
    offset: int = 0,
) -> ExecutionListResponse:
    db = get_pool()
    # Verify automation exists and belongs to `org_id` first (tenant isolation).
    if await repo.get_by_id(db, org_id=org_id, automation_id=automation_id) is None:
        raise NotFoundException("Automation not found")

    items, total = await exec_repo.list_executions_by_automation(
        db,
        org_id=org_id,
        automation_id=automation_id,
        status=status.value if status is not None else None,
        limit=limit,
        offset=offset,
    )
    return ExecutionListResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


async def get_automation_execution_detail(
    *,
    org_id: UUID,
    automation_id: UUID,
    execution_id: UUID,
) -> ExecutionDetailResponse:
    db = get_pool()
    if await repo.get_by_id(db, org_id=org_id, automation_id=automation_id) is None:
        raise NotFoundException("Automation not found")

    summary = await exec_repo.get_execution_by_id(
        db,
        org_id=org_id,
        automation_id=automation_id,
        execution_id=execution_id,
    )
    if summary is None:
        raise NotFoundException("Automation execution not found")

    steps = await exec_repo.list_steps_for_execution(
        db,
        org_id=org_id,
        execution_id=execution_id,
    )
    return ExecutionDetailResponse(
        **summary.model_dump(),
        steps=steps,
    )


async def get_automation_analytics(
    *,
    org_id: UUID,
    automation_id: UUID,
) -> AutomationAnalyticsResponse:
    db = get_pool()
    if await repo.get_by_id(db, org_id=org_id, automation_id=automation_id) is None:
        raise NotFoundException("Automation not found")

    return await exec_repo.get_analytics_by_automation(
        db,
        org_id=org_id,
        automation_id=automation_id,
    )


# =============================================================================
# PART B — Append these 3 routes to `app/modules/automations/router.py`
#          (Import `ExecutionStatus` from `app.modules.automations.enums`!)
# =============================================================================
#
# @router.get("/{automation_id}/executions")
# async def list_executions(
#     automation_id: UUID,
#     current_user: OrgUserDep,
#     status: ExecutionStatus | None = Query(default=None),
#     limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
#     offset: int = Query(default=0, ge=0),
# ) -> dict:
#     assert current_user.org_id is not None
#     result = await service.list_automation_executions(
#         org_id=current_user.org_id,
#         automation_id=automation_id,
#         status=status,
#         limit=limit,
#         offset=offset,
#     )
#     return success_response(
#         data=result.model_dump(mode="json"),
#         message="Automation executions retrieved successfully",
#     )
#
#
# @router.get("/{automation_id}/executions/{execution_id}")
# async def get_execution_detail(
#     automation_id: UUID,
#     execution_id: UUID,
#     current_user: OrgUserDep,
# ) -> dict:
#     assert current_user.org_id is not None
#     result = await service.get_automation_execution_detail(
#         org_id=current_user.org_id,
#         automation_id=automation_id,
#         execution_id=execution_id,
#     )
#     return success_response(
#         data=result.model_dump(mode="json"),
#         message="Automation execution detail retrieved successfully",
#     )
#
#
# @router.get("/{automation_id}/analytics")
# async def get_analytics(
#     automation_id: UUID,
#     current_user: OrgUserDep,
# ) -> dict:
#     assert current_user.org_id is not None
#     result = await service.get_automation_analytics(
#         org_id=current_user.org_id,
#         automation_id=automation_id,
#     )
#     return success_response(
#         data=result.model_dump(mode="json"),
#         message="Automation analytics retrieved successfully",
#     )
