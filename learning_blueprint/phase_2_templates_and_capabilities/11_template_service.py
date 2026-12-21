"""
===============================================================================
LEARNING BLUEPRINT — PHASE 2, STEP 11
===============================================================================
WHERE TO ADD:
    app/modules/automations/template_service.py

WHAT THIS CODE DOES:
    Merges PostgreSQL `automation_templates` rows with the live Python
    `TemplateRegistry` (JSON Schema + triggers/actions) and
    `PlatformPolicyRegistry` (capabilities + optional real-time eligibility
    check for a specific `connected_account_id`).

WHY IT EXISTS:
    1. Only returns templates that are BOTH enabled in PostgreSQL AND
       registered in Python (so a stray DB row without code never breaks UI!).
    2. When the frontend passes `?connected_account_id=<uuid>`, immediately
       validates that account (tenant-scoped to `org_id`!) and returns exact
       missing permissions or token issues before the user even starts editing!
===============================================================================
"""

from __future__ import annotations

from uuid import UUID

from app.core.database import get_pool
from app.core.exceptions import NotFoundException
from app.modules.automations import template_repository as repo
from app.modules.automations.capabilities import (
    AccountCapabilityContext,
    platform_policy_registry,
)
from app.modules.automations.template_schemas import (
    AccountEligibilitySummary,
    TemplateCapabilityItem,
    TemplateCatalogResponse,
)
from app.modules.automations.templates.registry import template_registry
from app.modules.connected_accounts import repository as accounts_repo


async def list_templates(
    *,
    org_id: UUID,
    platform: str | None = None,
    connected_account_id: UUID | None = None,
) -> list[TemplateCatalogResponse]:
    """
    List available automation templates with frontend JSON Schema & capabilities.
    If `connected_account_id` is provided, verifies tenant ownership and computes
    live capability eligibility for each template.
    """
    db = get_pool()
    account_ctx: AccountCapabilityContext | None = None

    if connected_account_id is not None:
        acc_row = await accounts_repo.get_capability_context(
            db,
            org_id=org_id,
            account_id=connected_account_id,
        )
        if acc_row is None:
            raise NotFoundException("Connected account not found")
        account_ctx = AccountCapabilityContext.from_record(acc_row)
        # Scope template listing to the selected account's platform automatically.
        if platform is None:
            platform = account_ctx.platform

    db_rows = await repo.list_enabled_templates(db, platform=platform)
    results: list[TemplateCatalogResponse] = []

    for row in db_rows:
        tpl = template_registry.find(row["platform"], row["slug"])
        if tpl is None:
            # Skip DB rows whose Python implementation is not registered yet.
            continue

        contract = tpl.export_frontend_contract()
        policy = platform_policy_registry.get(row["platform"])
        cap_catalog = policy.list_capabilities()

        cap_items: list[TemplateCapabilityItem] = []
        seen_codes: set[str] = set()

        for cap_code, is_required in [
            *((c, True) for c in tpl.metadata.required_capabilities),
            *((c, False) for c in tpl.metadata.optional_capabilities),
            *((c, False) for c in tpl.metadata.unsupported_capabilities),
        ]:
            if cap_code in seen_codes:
                continue
            seen_codes.add(cap_code)
            spec = cap_catalog.get(cap_code)
            if spec is not None:
                cap_items.append(
                    TemplateCapabilityItem(
                        code=spec.code,
                        name=spec.name,
                        description=spec.description,
                        status=spec.status,
                        required=is_required,
                        restriction_note=spec.restriction_note,
                    )
                )

        eligibility_summary: AccountEligibilitySummary | None = None
        if account_ctx is not None and account_ctx.platform == row["platform"]:
            check = policy.evaluate_account_for_capabilities(
                account_ctx,
                required_capabilities=tpl.metadata.required_capabilities,
            )
            eligibility_summary = AccountEligibilitySummary(
                connected_account_id=account_ctx.account_id,
                is_eligible=check.is_eligible,
                missing_permissions=list(check.missing_permissions),
                unsupported_capabilities=list(check.unsupported_capabilities),
                reasons=check.to_error_details()["reasons"],
            )

        results.append(
            TemplateCatalogResponse(
                id=row["id"],
                platform=row["platform"],
                slug=row["slug"],
                name=row["name"],
                description=row["description"],
                category=row["category"],
                icon=row["icon"],
                version=int(row["version"]),
                schema_version=int(row["schema_version"]),
                trigger_type=contract["trigger_type"],
                supported_conditions=contract["supported_conditions"],
                supported_actions=contract["supported_actions"],
                capabilities=cap_items,
                config_json_schema=contract["json_schema"],
                account_eligibility=eligibility_summary,
            )
        )

    return results
