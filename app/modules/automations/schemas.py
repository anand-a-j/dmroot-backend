# WHAT THIS CODE DOES:
#     Defines the Pydantic request and response models for Automation CRUD &
#     lifecycle endpoints (`/api/v1/automations/*`).

# WHY IT EXISTS:
#     1. `extra="forbid"` on write schemas prevents mass-assignment attacks
#        (a client cannot sneak `org_id`, `status="active"`, `platform`, or
#        `template_id` into `POST` or `PATCH` payloads).
#     2. `config` is typed as `dict[str, Any]` at the HTTP boundary and then
#        strictly validated in `service.py` by the selected template's Pydantic
#        model (`CommentToDmConfigV1`, etc.), keeping the router 100% generic!


from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.modules.automations.enums import AutomationStatus


class AutomationCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    connected_account_id: UUID
    template_slug: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=2, max_length=150)
    description: str = Field(default="", max_length=500)
    priority: int = Field(default=0, ge=-1000, le=1000)
    stop_other_automations: bool = True
    config: dict[str, Any] = Field(default_factory=dict)

    @field_validator("template_slug", "name")
    @classmethod
    def strip_nonempty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank")
        return cleaned


class AutomationUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=2, max_length=150)
    description: str | None = Field(default=None, max_length=500)
    priority: int | None = Field(default=None, ge=-1000, le=1000)
    stop_other_automations: bool | None = None
    config: dict[str, Any] | None = None

    @field_validator("name")
    @classmethod
    def strip_optional_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("name must not be blank")
        return cleaned


class AutomationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    org_id: UUID
    connected_account_id: UUID
    platform: str
    template_id: UUID
    template_slug: str
    template_version: int
    schema_version: int
    name: str
    description: str
    status: AutomationStatus
    trigger_type: str
    priority: int
    stop_other_automations: bool
    config: dict[str, Any]
    created_by_user_id: UUID | None = None
    activated_at: datetime | None = None
    paused_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class AutomationListResponse(BaseModel):
    items: list[AutomationResponse]
    total: int
    limit: int
    offset: int


class AutomationPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    platform: str = Field(default="instagram", min_length=1, max_length=30)
    template_slug: str = Field(default="comment_to_dm", min_length=1, max_length=100)
    config: dict[str, Any] = Field(default_factory=dict)
    sample_username: str = Field(default="alex_creator", min_length=1, max_length=50)
