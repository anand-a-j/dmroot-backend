from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.enum.billing import (
    BillingInterval,
    Currency,
    FeatureType,
    OverrideType,
    PaymentProviderType,
    SubscriptionStatus,
    TopupPurchaseStatus,
)


# ---------------------------------------------------------------------------
# Public Catalog Schemas
# ---------------------------------------------------------------------------


class PlanPriceResponse(BaseModel):
    id: UUID
    currency: Currency
    amount: int
    billing_interval: BillingInterval
    provider: PaymentProviderType


class PlanEntitlementResponse(BaseModel):
    feature_code: str
    feature_name: str
    feature_description: str
    feature_type: FeatureType
    limit_value: int | None
    is_unlimited: bool


class PlanCatalogItem(BaseModel):
    id: UUID
    code: str
    name: str
    description: str
    prices: list[PlanPriceResponse]
    entitlements: list[PlanEntitlementResponse]


class TopupProductResponse(BaseModel):
    id: UUID
    feature_code: str
    name: str
    description: str
    quantity: int
    currency: Currency
    amount: int
    provider: PaymentProviderType


# ---------------------------------------------------------------------------
# Checkout, Downgrade, Cancel Schemas
# ---------------------------------------------------------------------------


class CheckoutRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    checkout_type: Literal["subscription", "topup"] = "subscription"
    plan_price_id: UUID | None = None
    topup_product_id: UUID | None = None
    idempotency_key: str = Field(min_length=4, max_length=255)
    start_trial: bool = False

    @model_validator(mode="after")
    def validate_target(self) -> "CheckoutRequest":
        if not self.idempotency_key.strip():
            raise ValueError("idempotency_key must not be blank")
        if self.checkout_type == "subscription":
            if self.plan_price_id is None:
                raise ValueError("plan_price_id is required for subscription checkout")
            if self.topup_product_id is not None:
                raise ValueError(
                    "topup_product_id is not allowed for subscription checkout"
                )
        else:
            if self.topup_product_id is None:
                raise ValueError("topup_product_id is required for topup checkout")
            if self.plan_price_id is not None:
                raise ValueError("plan_price_id is not allowed for topup checkout")
            if self.start_trial:
                raise ValueError("start_trial is only valid for subscription checkout")
        return self


class CheckoutResponse(BaseModel):
    status: str
    bypassed: bool
    checkout_type: Literal["subscription", "topup"]
    subscription_id: UUID | None = None
    topup_purchase_id: UUID | None = None
    checkout_url: str | None = None
    plan_code: str | None = None
    subscription_status: SubscriptionStatus | None = None
    topup_status: TopupPurchaseStatus | None = None
    currency: Currency
    amount: int
    scheduled_for_next_renewal: bool = False


class DowngradeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_plan_price_id: UUID


class DowngradeResponse(BaseModel):
    subscription_id: UUID
    current_plan_id: UUID
    current_plan_code: str
    pending_plan_id: UUID
    pending_plan_code: str
    pending_plan_price_id: UUID
    effective_at: datetime


class CancelResponse(BaseModel):
    subscription_id: UUID
    status: SubscriptionStatus
    cancel_at_period_end: bool
    canceled_at: datetime | None
    current_period_end: datetime


# ---------------------------------------------------------------------------
# Webhook Response
# ---------------------------------------------------------------------------


class WebhookProcessResponse(BaseModel):
    event_id: UUID | None = None
    provider_event_id: str
    status: str
    duplicate: bool = False
    ignored_out_of_order: bool = False


# ---------------------------------------------------------------------------
# Superadmin Manual Billing Assignment Schemas
# ---------------------------------------------------------------------------


class AdminOverrideSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    feature_code: str = Field(min_length=1, max_length=100)
    override_type: OverrideType
    value: int | None = None
    priority: int = 0
    reason: str = Field(min_length=1, max_length=500)
    expires_at: datetime | None = None

    @model_validator(mode="after")
    def validate_override(self) -> "AdminOverrideSpec":
        if self.override_type is OverrideType.ADD:
            if self.value is None or self.value <= 0:
                raise ValueError("ADD override requires a positive integer value")
        elif self.value is not None and self.value < 0:
            raise ValueError("SET override value must be NULL (unlimited) or >= 0")
        return self


class AdminBillingAssignRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    org_id: UUID
    action: Literal[
        "assign_plan",
        "extend_period",
        "create_override",
        "revoke_overrides",
        "cancel_immediately",
    ]
    plan_id: UUID | None = None
    plan_code: str | None = None
    plan_price_id: UUID | None = None
    status: SubscriptionStatus = SubscriptionStatus.ACTIVE
    currency: Currency = Currency.INR
    amount: int = Field(default=0, ge=0)
    period_start: datetime | None = None
    period_end: datetime | None = None
    extend_days: int | None = Field(default=None, ge=1, le=3650)
    override: AdminOverrideSpec | None = None
    feature_code: str | None = None
    override_id: UUID | None = None
    reason: str = Field(default="Manual platform administration", max_length=500)

    @model_validator(mode="after")
    def validate_action_fields(self) -> "AdminBillingAssignRequest":
        if self.action == "assign_plan":
            if self.plan_id is None and not self.plan_code:
                raise ValueError("assign_plan requires plan_id or plan_code")
            if self.status not in (
                SubscriptionStatus.ACTIVE,
                SubscriptionStatus.TRIALING,
            ):
                raise ValueError("assign_plan status must be 'active' or 'trialing'")
            if (
                self.period_start is not None
                and self.period_end is not None
                and self.period_end <= self.period_start
            ):
                raise ValueError("period_end must be after period_start")
        elif self.action == "extend_period":
            if self.period_end is None and self.extend_days is None:
                raise ValueError("extend_period requires period_end or extend_days")
        elif self.action == "create_override":
            if self.override is None:
                raise ValueError("create_override requires override payload")
        return self


class AdminBillingAssignResponse(BaseModel):
    org_id: UUID
    action: str
    subscription_id: UUID | None = None
    override_id: UUID | None = None
    revoked_count: int = 0
    status: str
