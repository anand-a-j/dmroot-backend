# WHAT THIS CODE DOES:
#     Exposes all shared Automation & Template REST endpoints under
#     `/api/v1/automations`:
#       - GET    /api/v1/automations/templates             (Phase 2 discovery)
#       - GET    /api/v1/automations                       (list org automations)
#       - POST   /api/v1/automations                       (create draft — admin)
#       - GET    /api/v1/automations/{automation_id}       (get one)
#       - PATCH  /api/v1/automations/{automation_id}       (update — admin)
#       - DELETE /api/v1/automations/{automation_id}       (soft delete — admin)
#       - POST   /api/v1/automations/{automation_id}/activate  (activate — admin)
#       - POST   /api/v1/automations/{automation_id}/pause     (pause — admin)

# WHY IT EXISTS:
#     - Keeps routers thin (zero SQL, zero business rules, standard `success_response`).
#     - IMPORTANT ROUTE ORDER: `GET /templates` MUST appear BEFORE `GET /{automation_id}`
#       so FastAPI matches `/automations/templates` statically instead of trying to
#       parse `"templates"` as a UUID `automation_id`!


from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Query

from app.core.constants import DEFAULT_PAGE_SIZE, MAX_PAGE_SIZE
from app.core.responses import success_response
from app.modules.auth.dependencies import AdminUserDep, OrgUserDep
from app.modules.automations import service, template_service
from app.modules.automations.enums import AutomationStatus, ExecutionStatus
from app.modules.automations.schemas import (
    AutomationCreateRequest,
    AutomationPreviewRequest,
    AutomationUpdateRequest,
)

router = APIRouter(prefix="/automations", tags=["automations"])


# -----------------------------------------------------------------------------
# Template Discovery (MUST be defined BEFORE `/{automation_id}`!)
# -----------------------------------------------------------------------------
@router.get("/templates")
async def list_automation_templates(
    current_user: OrgUserDep,
    platform: str | None = Query(default=None),
    connected_account_id: UUID | None = Query(default=None),
) -> dict:
    """
    List enabled automation templates with JSON Schema & capability specs.
    Pass `connected_account_id` to include live account readiness checks.
    """
    assert current_user.org_id is not None
    templates = await template_service.list_templates(
        org_id=current_user.org_id,
        platform=platform,
        connected_account_id=connected_account_id,
    )
    return success_response(
        data=[t.model_dump(mode="json") for t in templates],
        message="Automation templates retrieved successfully",
    )


@router.post("/preview")
async def preview_automation(
    payload: AutomationPreviewRequest,
    current_user: OrgUserDep,
) -> dict:
    """Validate draft config and return visual workflow blocks + rendered DM previews."""
    assert current_user.org_id is not None
    preview = service.preview_automation_config(payload=payload)
    return success_response(
        data=preview,
        message="Automation preview generated successfully",
    )


# Automation CRUD & Lifecycle
@router.get("")
async def list_automations(
    current_user: OrgUserDep,
    platform: str | None = Query(default=None),
    connected_account_id: UUID | None = Query(default=None),
    status: AutomationStatus | None = Query(default=None),
    limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    offset: int = Query(default=0, ge=0),
) -> dict:
    assert current_user.org_id is not None
    result = await service.list_automations(
        org_id=current_user.org_id,
        platform=platform,
        connected_account_id=connected_account_id,
        status=status,
        limit=limit,
        offset=offset,
    )
    return success_response(
        data=result.model_dump(mode="json"),
        message="Automations retrieved successfully",
    )


@router.post("", status_code=201)
async def create_automation(
    payload: AutomationCreateRequest,
    current_user: AdminUserDep,
) -> dict:
    assert current_user.org_id is not None
    result = await service.create_automation(
        org_id=current_user.org_id,
        created_by_user_id=current_user.id,
        payload=payload,
    )
    return success_response(
        data=result.model_dump(mode="json"),
        message="Automation draft created successfully",
    )


@router.get("/{automation_id}")
async def get_automation(
    automation_id: UUID,
    current_user: OrgUserDep,
) -> dict:
    assert current_user.org_id is not None
    result = await service.get_automation(
        org_id=current_user.org_id,
        automation_id=automation_id,
    )
    return success_response(
        data=result.model_dump(mode="json"),
        message="Automation retrieved successfully",
    )


@router.patch("/{automation_id}")
async def update_automation(
    automation_id: UUID,
    payload: AutomationUpdateRequest,
    current_user: AdminUserDep,
) -> dict:
    assert current_user.org_id is not None
    result = await service.update_automation(
        org_id=current_user.org_id,
        automation_id=automation_id,
        payload=payload,
    )
    return success_response(
        data=result.model_dump(mode="json"),
        message="Automation updated successfully",
    )


@router.post("/{automation_id}/activate")
async def activate_automation(
    automation_id: UUID,
    current_user: AdminUserDep,
) -> dict:
    assert current_user.org_id is not None
    result = await service.activate_automation(
        org_id=current_user.org_id,
        automation_id=automation_id,
    )
    return success_response(
        data=result.model_dump(mode="json"),
        message="Automation activated successfully",
    )


@router.post("/{automation_id}/pause")
async def pause_automation(
    automation_id: UUID,
    current_user: AdminUserDep,
) -> dict:
    assert current_user.org_id is not None
    result = await service.pause_automation(
        org_id=current_user.org_id,
        automation_id=automation_id,
    )
    return success_response(
        data=result.model_dump(mode="json"),
        message="Automation paused successfully",
    )


@router.delete("/{automation_id}")
async def delete_automation(
    automation_id: UUID,
    current_user: AdminUserDep,
) -> dict:
    assert current_user.org_id is not None
    await service.delete_automation(
        org_id=current_user.org_id,
        automation_id=automation_id,
    )
    return success_response(
        data={"id": str(automation_id), "deleted": True},
        message="Automation deleted successfully",
    )


# Executor
@router.get("/{automation_id}/executions")
async def list_executions(
    automation_id: UUID,
    current_user: OrgUserDep,
    status: ExecutionStatus | None = Query(default=None),
    limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    offset: int = Query(default=0, ge=0),
) -> dict:
    assert current_user.org_id is not None
    result = await service.list_automation_executions(
        org_id=current_user.org_id,
        automation_id=automation_id,
        status=status,
        limit=limit,
        offset=offset,
    )
    return success_response(
        data=result.model_dump(mode="json"),
        message="Automation executions retrieved successfully",
    )


@router.get("/{automation_id}/executions/{execution_id}")
async def get_execution_detail(
    automation_id: UUID,
    execution_id: UUID,
    current_user: OrgUserDep,
) -> dict:
    assert current_user.org_id is not None
    result = await service.get_automation_execution_detail(
        org_id=current_user.org_id,
        automation_id=automation_id,
        execution_id=execution_id,
    )
    return success_response(
        data=result.model_dump(mode="json"),
        message="Automation execution detail retrieved successfully",
    )


@router.get("/{automation_id}/analytics")
async def get_analytics(
    automation_id: UUID,
    current_user: OrgUserDep,
) -> dict:
    assert current_user.org_id is not None
    result = await service.get_automation_analytics(
        org_id=current_user.org_id,
        automation_id=automation_id,
    )
    return success_response(
        data=result.model_dump(mode="json"),
        message="Automation analytics retrieved successfully",
    )


@router.get("/{automation_id}/leads")
async def list_leads(
    automation_id: UUID,
    current_user: OrgUserDep,
    limit: int = Query(default=DEFAULT_PAGE_SIZE, ge=1, le=MAX_PAGE_SIZE),
    offset: int = Query(default=0, ge=0),
) -> dict:
    """List emails and structured lead fields captured by one automation."""
    assert current_user.org_id is not None
    result = await service.list_automation_leads(
        org_id=current_user.org_id,
        automation_id=automation_id,
        limit=limit,
        offset=offset,
    )
    return success_response(
        data=result.model_dump(mode="json"),
        message="Automation leads retrieved successfully",
    )
