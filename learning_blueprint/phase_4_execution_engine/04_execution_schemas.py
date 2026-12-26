"""
===============================================================================
LEARNING BLUEPRINT — PHASE 4, STEP 4
===============================================================================
WHERE TO ADD:
    app/modules/automations/execution_schemas.py

WHAT THIS CODE DOES:
    Defines safe customer-facing API schemas for execution history, per-step
    diagnostics, and automation analytics counters (Section 19).

WHY IT EXISTS:
    Ensures execution APIs expose helpful operational metrics (duration, step
    outcomes, provider message IDs, sanitized error codes) without EVER leaking
    tokens, raw Meta payloads, or customer message text PII.
===============================================================================
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.modules.automations.enums import ExecutionStatus, StepStatus, StepType


class StepExecutionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    step_id: str
    step_type: StepType
    action_type: str | None = None
    step_order: int
    status: StepStatus
    provider_reference_id: str | None = None
    usage_reservation_id: UUID | None = None
    retry_count: int
    error_code: str | None = None
    error_message: str | None = None
    result_metadata: dict[str, Any]
    started_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime


class ExecutionSummaryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    automation_id: UUID
    connected_account_id: UUID
    platform: str
    trigger_type: str
    external_event_key: str
    status: ExecutionStatus
    current_step_id: str | None = None
    attempt_count: int
    error_code: str | None = None
    error_message: str | None = None
    correlation_id: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    duration_ms: int | None = None
    created_at: datetime


class ExecutionDetailResponse(ExecutionSummaryResponse):
    steps: list[StepExecutionResponse]


class ExecutionListResponse(BaseModel):
    items: list[ExecutionSummaryResponse]
    total: int
    limit: int
    offset: int


class AutomationAnalyticsResponse(BaseModel):
    automation_id: UUID
    total_executions: int = 0
    succeeded: int = 0
    partially_succeeded: int = 0
    failed: int = 0
    skipped: int = 0
    pending: int = 0
    processing: int = 0
    waiting: int = 0
    cancelled: int = 0
    needs_attention: int = 0
