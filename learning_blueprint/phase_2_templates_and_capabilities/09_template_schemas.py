"""
===============================================================================
LEARNING BLUEPRINT — PHASE 2, STEP 9
===============================================================================
WHERE TO ADD:
    app/modules/automations/template_schemas.py

WHAT THIS CODE DOES:
    Defines the Pydantic response contract for `GET /api/v1/automations/templates`
    (Section 16 — Frontend Template Configuration Contract).

WHY IT EXISTS:
    Allows the frontend workspace (Instagram / future WhatsApp / Telegram) to
    dynamically render configuration forms, display capability requirements,
    highlight unsupported features honestly, and show live readiness when a
    specific `?connected_account_id=...` is passed!
===============================================================================
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from pydantic import BaseModel

from app.modules.automations.enums import CapabilityStatus


class TemplateCapabilityItem(BaseModel):
    code: str
    name: str
    description: str
    status: CapabilityStatus
    required: bool
    restriction_note: str | None = None


class AccountEligibilitySummary(BaseModel):
    connected_account_id: UUID
    is_eligible: bool
    missing_permissions: list[str]
    unsupported_capabilities: list[str]
    reasons: list[dict[str, Any]]


class TemplateCatalogResponse(BaseModel):
    id: UUID
    platform: str
    slug: str
    name: str
    description: str
    category: str
    icon: str
    version: int
    schema_version: int
    trigger_type: str
    supported_conditions: list[str]
    supported_actions: list[str]
    capabilities: list[TemplateCapabilityItem]
    config_json_schema: dict[str, Any]
    account_eligibility: AccountEligibilitySummary | None = None
