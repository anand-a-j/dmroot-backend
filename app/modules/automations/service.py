# WHAT THIS CODE DOES:
#     Orchestrates all Automation CRUD & lifecycle business workflows:
#       - `create_automation`: verifies account ownership, enabled template,
#         platform compatibility, and strict Pydantic config validation; saves draft.
#       - `get_automation` / `list_automations`: tenant-isolated reads.
#       - `update_automation`: validates new config; if active, re-verifies
#         connected account capabilities before committing!
#       - `activate_automation`: inside ONE PostgreSQL transaction:
#           1. Locks automation row `FOR UPDATE`
#           2. Validates status transition (`draft`/`paused` -> `active`)
#           3. Re-validates config against template schema
#           4. Runs `PlatformPolicyEvaluator` (active account, valid token,
#              webhook subscribed, required OAuth scopes present!)
#           5. Atomically enforces billing static limit (`ig.automations_active`)
#              via `entitlement_service.enforce_static_limit_in_tx`
#              (uses `pg_advisory_xact_lock` so concurrent requests cannot race!)
#           6. Updates status to `active` and commits.
#       - `pause_automation` / `delete_automation`: transactional state transitions.

# WHY IT EXISTS:
#     Centralizes every authorization, validation, capability, and quota rule in
#     the service layer—routers remain thin HTTP adapters and never touch SQL!

from __future__ import annotations

import logging
from datetime import UTC, datetime
from uuid import UUID

from app.core.database import get_pool, transaction
from app.core.enum.platform import PlatformAccountStatus
from app.core.exceptions import (
    BadRequestException,
    InvalidStateTransitionException,
    NotFoundException,
)
from app.modules.automations import execution_repository as exec_repo
from app.modules.automations import policies
from app.modules.automations import repository as repo
from app.modules.automations import template_repository as tpl_repo
from app.modules.automations.capabilities import (
    AccountCapabilityContext,
    platform_policy_registry,
)
from app.modules.automations.enums import AutomationStatus, ExecutionStatus
from app.modules.automations.execution_schemas import (
    AutomationAnalyticsResponse,
    ExecutionDetailResponse,
    ExecutionListResponse,
)
from app.modules.automations.schemas import (
    AutomationCreateRequest,
    AutomationListResponse,
    AutomationPreviewRequest,
    AutomationResponse,
    AutomationUpdateRequest,
)
from app.modules.automations.templates.registry import template_registry
from app.modules.connected_accounts import repository as accounts_repo
from app.modules.contacts import repository as contacts_repo
from app.modules.contacts.schemas import CapturedLeadListResponse
from app.modules.entitlements.service import entitlement_service

logger = logging.getLogger(__name__)


async def create_automation(
    *,
    org_id: UUID,
    created_by_user_id: UUID,
    payload: AutomationCreateRequest,
) -> AutomationResponse:
    """Create a validated draft automation attached to one connected account."""
    async with transaction() as conn:
        # 1. Verify connected account belongs to THIS organization (tenant isolation).
        acc_row = await accounts_repo.get_capability_context(
            db=conn,
            org_id=org_id,
            account_id=payload.connected_account_id,
        )
        if acc_row is None:
            raise NotFoundException("Connected account not found")

        account = AccountCapabilityContext.from_record(acc_row)
        if account.status == PlatformAccountStatus.DISCONNECTED.value:
            raise BadRequestException(
                "Cannot create an automation for a disconnected account",
            )

        # 2. Verify template exists in PostgreSQL, is enabled, and matches account platform.
        db_template = await tpl_repo.get_template_by_platform_and_slug(
            db=conn,
            platform=account.platform,
            slug=payload.template_slug,
        )
        if db_template is None:
            raise NotFoundException(
                f"Automation template '{account.platform}/{payload.template_slug}' not found"
            )
        if not db_template["is_enabled"]:
            raise BadRequestException(
                f"Template '{account.platform}/{payload.template_slug} is currently disabled"
            )

        # 3. Validate config strictly using the registered Python template class.
        template = template_registry.get(
            platform=account.platform,
            slug=payload.template_slug,
        )
        validated_config = template.validate_config(
            raw_config=payload.config,
        )

        # 4. Verify requested capabilities are not platform-unsupported (never silently skip!).
        required_caps = template.required_capabilities_for_config(
            config=validated_config
        )
        policy = platform_policy_registry.get(platform=account.platform)
        cap_catalog = policy.list_capabilities()
        for cap_code in required_caps:
            spec = cap_catalog.get(cap_code)
            if spec is not None and spec.status.value == "unsupported":
                raise BadRequestException(
                    message=spec.restriction_note
                    or f"Capability '{cap_code}' is unsupported on {account.platform}",
                    details={"unsupported_capability": cap_code},
                )

        automation = await repo.insert_automation(
            conn,
            org_id=org_id,
            connected_account_id=account.account_id,
            platform=account.platform,
            template_id=db_template["id"],
            template_slug=db_template["slug"],
            template_version=int(db_template["version"]),
            schema_version=template.metadata.schema_version,
            name=payload.name,
            description=payload.description,
            trigger_type=template.metadata.trigger_type,
            priority=payload.priority,
            stop_other_automations=payload.stop_other_automations,
            config=validated_config.model_dump(mode="json"),
            created_by_user_id=created_by_user_id,
        )

    logger.info(
        "automation_draft_created",
        extra={
            "org_id": str(org_id),
            "automation_id": str(automation.id),
            "platform": automation.platform,
            "template_slug": automation.template_slug,
        },
    )
    return automation


async def get_automation(
    *,
    org_id: UUID,
    automation_id: UUID,
) -> AutomationResponse:
    automation = await repo.get_by_id(
        get_pool(),
        org_id=org_id,
        automation_id=automation_id,
    )
    if automation is None:
        raise NotFoundException("Automation not found")
    return automation


async def list_automations(
    *,
    org_id: UUID,
    platform: str | None = None,
    connected_account_id: UUID | None = None,
    status: AutomationStatus | None = None,
    limit: int = 20,
    offset: int = 0,
) -> AutomationListResponse:
    items, total = await repo.list_by_org(
        get_pool(),
        org_id=org_id,
        platform=platform,
        connected_account_id=connected_account_id,
        status=status.value if status is not None else None,
        limit=limit,
        offset=offset,
    )
    return AutomationListResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


async def update_automation(
    *,
    org_id: UUID,
    automation_id: UUID,
    payload: AutomationUpdateRequest,
) -> AutomationResponse:
    async with transaction() as conn:
        current = await repo.lock_by_id(
            conn,
            org_id=org_id,
            automation_id=automation_id,
        )
        if current is None:
            raise NotFoundException("Automation not found")
        if current.status is AutomationStatus.ARCHIVED:
            raise InvalidStateTransitionException(
                "Archived automations cannot be modified"
            )

        new_config = current.config
        new_schema_version = current.schema_version

        if payload.config is not None:
            template = template_registry.get(current.platform, current.template_slug)
            validated = template.validate_config(payload.config)
            new_config = validated.model_dump(mode="json")
            new_schema_version = template.metadata.schema_version

            # If currently ACTIVE, re-verify the connected account supports every
            # capability required by the edited config!
            if current.status is AutomationStatus.ACTIVE:
                acc_row = await accounts_repo.get_capability_context(
                    conn,
                    org_id=org_id,
                    account_id=current.connected_account_id,
                )
                if acc_row is None:
                    raise NotFoundException("Connected account not found")
                account = AccountCapabilityContext.from_record(acc_row)
                policy = platform_policy_registry.get(current.platform)
                eligibility = policy.evaluate_account_for_capabilities(
                    account,
                    required_capabilities=template.required_capabilities_for_config(
                        validated
                    ),
                )
                if not eligibility.is_eligible:
                    raise BadRequestException(
                        message="Updated configuration requires capabilities not available on the connected account",
                        details=eligibility.to_error_details(),
                    )

        updated = await repo.update_automation(
            conn,
            org_id=org_id,
            automation_id=automation_id,
            name=payload.name if payload.name is not None else current.name,
            description=(
                payload.description
                if payload.description is not None
                else current.description
            ),
            priority=(
                payload.priority if payload.priority is not None else current.priority
            ),
            stop_other_automations=(
                payload.stop_other_automations
                if payload.stop_other_automations is not None
                else current.stop_other_automations
            ),
            config=new_config,
            schema_version=new_schema_version,
        )
        if updated is None:
            raise NotFoundException("Automation not found")
        return updated


async def activate_automation(
    *,
    org_id: UUID,
    automation_id: UUID,
    now: datetime | None = None,
) -> AutomationResponse:
    """
    Atomically validate capabilities + enforce plan static quota + activate!

    CONCURRENCY GUARANTEE:
    `entitlement_service.enforce_static_limit_in_tx` acquires a PostgreSQL
    transaction-scoped advisory lock on `(org_id, "ig.automations_active")`
    BEFORE counting active rows and updating status='active', preventing
    simultaneous activation requests from exceeding the organization's plan limit.
    """
    current_time = now or datetime.now(UTC)

    async with transaction() as conn:
        current = await repo.lock_by_id(
            conn,
            org_id=org_id,
            automation_id=automation_id,
        )
        if current is None:
            raise NotFoundException("Automation not found")

        # Idempotent: activating an already-active automation is a safe no-op.
        if current.status is AutomationStatus.ACTIVE:
            return current

        policies.validate_status_transition(current.status, AutomationStatus.ACTIVE)

        # 1. Re-validate saved config (handles older schema_version upgrades cleanly).
        template = template_registry.get(current.platform, current.template_slug)
        validated = template.validate_config(
            current.config,
            schema_version=current.schema_version,
        )

        # 2. Verify connected account health, webhook subscription & Meta OAuth scopes.
        acc_row = await accounts_repo.get_capability_context(
            conn,
            org_id=org_id,
            account_id=current.connected_account_id,
        )
        if acc_row is None:
            raise NotFoundException("Connected account not found")
        account = AccountCapabilityContext.from_record(acc_row)

        policy = platform_policy_registry.get(current.platform)
        eligibility = policy.evaluate_account_for_capabilities(
            account,
            required_capabilities=template.required_capabilities_for_config(validated),
            now=current_time,
        )
        if not eligibility.is_eligible:
            raise BadRequestException(
                message="Connected account does not meet capability requirements for activation",
                details=eligibility.to_error_details(),
            )

        # 3. Atomically enforce billing entitlement quota (`ig.automations_active`).
        feature_code = policies.active_automation_feature_code(current.platform)
        if feature_code is not None:
            await entitlement_service.enforce_static_limit_in_tx(
                conn,
                org_id=org_id,
                feature_code=feature_code,
                count_current=lambda tx_conn: repo.count_active_by_org_and_platform(
                    tx_conn,
                    org_id=org_id,
                    platform=current.platform,
                ),
                delta=1,
                now=current_time,
            )

        # 4. Transition to ACTIVE inside the same transaction!
        activated = await repo.set_status(
            conn,
            org_id=org_id,
            automation_id=automation_id,
            status=AutomationStatus.ACTIVE.value,
            activated_at=current_time,
        )
        if activated is None:
            raise NotFoundException("Automation not found")

    logger.info(
        "automation_activated",
        extra={
            "org_id": str(org_id),
            "automation_id": str(automation_id),
            "platform": activated.platform,
        },
    )
    return activated


async def pause_automation(
    *,
    org_id: UUID,
    automation_id: UUID,
    now: datetime | None = None,
) -> AutomationResponse:
    current_time = now or datetime.now(UTC)

    async with transaction() as conn:
        current = await repo.lock_by_id(
            conn,
            org_id=org_id,
            automation_id=automation_id,
        )
        if current is None:
            raise NotFoundException("Automation not found")

        if current.status is AutomationStatus.PAUSED:
            return current

        policies.validate_status_transition(current.status, AutomationStatus.PAUSED)

        paused = await repo.set_status(
            conn,
            org_id=org_id,
            automation_id=automation_id,
            status=AutomationStatus.PAUSED.value,
            paused_at=current_time,
        )
        if paused is None:
            raise NotFoundException("Automation not found")

    logger.info(
        "automation_paused",
        extra={"org_id": str(org_id), "automation_id": str(automation_id)},
    )
    return paused


async def delete_automation(
    *,
    org_id: UUID,
    automation_id: UUID,
    now: datetime | None = None,
) -> None:
    current_time = now or datetime.now(UTC)

    async with transaction() as conn:
        current = await repo.lock_by_id(
            conn,
            org_id=org_id,
            automation_id=automation_id,
        )
        if current is None:
            raise NotFoundException("Automation not found")

        deleted = await repo.soft_delete(
            conn,
            org_id=org_id,
            automation_id=automation_id,
            now=current_time,
        )
        if not deleted:
            raise NotFoundException("Automation not found")

    logger.info(
        "automation_deleted",
        extra={"org_id": str(org_id), "automation_id": str(automation_id)},
    )


# Executor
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


def preview_automation_config(
    *,
    payload: AutomationPreviewRequest,
) -> dict:
    """Validate draft config and build visual workflow blocks & sample DM previews."""
    tpl = template_registry.get(payload.platform, payload.template_slug)
    validated = tpl.validate_config(payload.config)
    if hasattr(tpl, "build_visual_preview"):
        return tpl.build_visual_preview(
            validated, sample_username=payload.sample_username
        )
    plan = tpl.compile_plan(validated)
    return {
        "template_slug": tpl.metadata.slug,
        "schema_version": tpl.metadata.schema_version,
        "compiled_step_count": len(plan.steps),
    }


async def list_automation_leads(
    *,
    org_id: UUID,
    automation_id: UUID,
    limit: int = 20,
    offset: int = 0,
) -> CapturedLeadListResponse:
    db = get_pool()
    if await repo.get_by_id(db, org_id=org_id, automation_id=automation_id) is None:
        raise NotFoundException("Automation not found")
    items, total = await contacts_repo.list_leads_by_automation(
        db,
        org_id=org_id,
        automation_id=automation_id,
        limit=limit,
        offset=offset,
    )
    return CapturedLeadListResponse(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )
