from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.core.enum.billing import (
    BillingInterval,
    Currency,
    FeatureType,
    SubscriptionStatus,
    UsageEventStatus,
)


class ResolvedEntitlement(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    feature_code: str
    feature_type: FeatureType
    is_allowed: bool
    limit: int | None
    is_unlimited: bool
    subscription_status: SubscriptionStatus | None = None
    period_start: datetime | None = None
    period_end: datetime | None = None
    used_amount: int = 0
    reserved_amount: int = 0
    remaining_amount: int | None = None


class CachedFeatureLimit(BaseModel):
    feature_code: str
    feature_type: FeatureType
    is_allowed: bool
    limit: int | None
    is_unlimited: bool


class CachedOrgEntitlements(BaseModel):
    org_id: UUID
    subscription_status: SubscriptionStatus | None = None
    plan_code: str | None = None
    period_start: datetime | None = None
    period_end: datetime | None = None
    eligible_until: datetime | None = None
    features: dict[str, CachedFeatureLimit]


class UsageReservationResult(BaseModel):
    reservation_id: UUID
    org_id: UUID
    feature_code: str
    amount: int
    status: UsageEventStatus
    period_start: datetime
    period_end: datetime
    idempotency_key: str
    external_reference_id: str | None = None
    reused: bool = False


class PendingPlanSummary(BaseModel):
    plan_id: UUID
    plan_code: str
    plan_name: str
    plan_price_id: UUID
    billing_interval: BillingInterval
    currency: Currency
    amount: int


class BillingSummaryEntitlementItem(BaseModel):
    feature_code: str
    feature_name: str
    feature_type: FeatureType
    is_allowed: bool
    limit: int | None
    is_unlimited: bool
    used_amount: int = 0
    reserved_amount: int = 0
    remaining_amount: int | None = None


class BillingSummaryResponse(BaseModel):
    has_subscription: bool
    subscription_id: UUID | None = None
    plan_id: UUID | None = None
    plan_code: str | None = None
    plan_name: str | None = None
    subscription_status: SubscriptionStatus | None = None
    is_in_grace_period: bool = False
    billing_interval: BillingInterval | None = None
    currency: Currency | None = None
    amount: int | None = None
    current_period_start: datetime | None = None
    current_period_end: datetime | None = None
    cancel_at_period_end: bool = False
    canceled_at: datetime | None = None
    pending_downgrade: PendingPlanSummary | None = None
    entitlements: list[BillingSummaryEntitlementItem]


class UsageReconciliationSummary(BaseModel):
    periods_checked: int
    periods_repaired: int
    stale_reservations_found: int
    orgs_invalidated: int
