"""Pydantic response schemas for multi-platform contacts and captured automation leads."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict


class ContactResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    org_id: UUID
    connected_account_id: UUID
    platform: str
    external_user_id: str
    username: str | None = None
    display_name: str | None = None
    email: str | None = None
    email_captured_at: datetime | None = None
    is_following: bool | None = None
    follow_checked_at: datetime | None = None
    last_interacted_at: datetime | None = None
    opted_out: bool = False
    created_at: datetime
    updated_at: datetime


class ContactListResponse(BaseModel):
    items: list[ContactResponse]
    total: int
    limit: int
    offset: int


class CapturedLeadResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    contact_id: UUID
    automation_id: UUID
    execution_id: UUID
    platform: str
    external_user_id: str
    username: str | None = None
    field_name: str
    field_value: str
    created_at: datetime


class CapturedLeadListResponse(BaseModel):
    items: list[CapturedLeadResponse]
    total: int
    limit: int
    offset: int
